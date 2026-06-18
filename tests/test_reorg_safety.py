"""
Spec-based adversarial tests for folder-reorganization SAFETY.

The danger these guard against is data loss / misfiling of IRREPLACEABLE camera
media during the plan -> execute reorg step:
  * a greedy audio/photo walk-up that ENGULFS a video folder, an unrelated
    deliverable, or unknown media into Audio/ or Photos/;
  * a recorder/photo model folder name leaked from an unrelated ANCESTOR;
  * a numbered DNG motion sequence mistaken for stills;
  * an all-MP3 companion card silently attributed to the WRONG recorder;
  * two distinct offloads silently merged into one destination.

These tests are written against the SPEC, not against the current engine, so
some will FAIL until the corresponding fix lands. Each failure documents a real
greedy-walk-up bug.

PRIMARY (representation-independent) INVARIANT
----------------------------------------------
A folder that should not be moved must NOT appear as the SOURCE of any
EXECUTABLE move (``plan.moves``). We assert that first via realpath-normalized
move sources (``_move_sources``). Whether the unsafe folder is additionally
surfaced in ``plan.blocked`` / ``plan.needs_review`` is secondary — checked
after the primary invariant where the spec calls for it.

Nothing here touches real media: every test builds a fake card tree of tiny
stub files in a tempfile.mkdtemp() tree and removes it in tearDown.
"""

import os
import shutil
import tempfile
import unittest

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
from resolve_proxy_transcode import scan_input_folder, build_reorganize_plan
from tests import fixtures as fx


# ---------------------------------------------------------------------------
# plan helpers (tolerate plan being a dataclass OR a dict) — mirror the
# helpers in tests/test_safety.py / tests/test_misidentification.py.
# ---------------------------------------------------------------------------

def _plan_dict(plan):
    return plan.to_dict() if hasattr(plan, "to_dict") else plan


def _plan_field(plan, name, default=None):
    d = _plan_dict(plan)
    if name in d:
        return d[name]
    return getattr(plan, name, default)


def _executable_moves(plan):
    """Every EXECUTABLE move (dicts with source/destination/media_type/model)."""
    moves = _plan_field(plan, "moves", []) or []
    out = []
    for m in moves:
        if isinstance(m, dict):
            out.append(m)
        else:
            out.append({
                "source": m.source,
                "destination": m.destination,
                "media_type": m.media_type,
                "camera_model": m.camera_model,
            })
    return out


def _real(path):
    return os.path.normpath(os.path.realpath(path))


def _move_sources(plan):
    """Realpath-normalized SOURCE of every executable move."""
    return [_real(m["source"]) for m in _executable_moves(plan)]


def _moves_of_type(plan, media_type):
    return [m for m in _executable_moves(plan)
            if m.get("media_type") == media_type]


def _review_sources(plan):
    items = _plan_field(plan, "needs_review", []) or []
    srcs = [(it.get("source") if isinstance(it, dict)
             else getattr(it, "source", None)) for it in items]
    return [_real(s) for s in srcs if s]


def _blocked_sources(plan):
    items = _plan_field(plan, "blocked", []) or []
    srcs = [(it.get("source") if isinstance(it, dict)
             else getattr(it, "source", None)) for it in items]
    return [_real(s) for s in srcs if s]


def _surfaced_anywhere(plan):
    """Sources surfaced in EITHER needs_review or blocked (secondary check)."""
    return set(_review_sources(plan)) | set(_blocked_sources(plan))


def _dest_components(dest):
    return os.path.normpath(dest).split(os.sep)


def _is_descendant(child, ancestor):
    """True if realpath(child) is at or under realpath(ancestor)."""
    a = _real(ancestor)
    c = _real(child)
    return c == a or c.startswith(a + os.sep)


# ===========================================================================
# (A) Recorder scope — recorder/model folder must come from the card's OWN
#     name, never from an unrelated ANCESTOR. Finding #10.
# ===========================================================================

class RecorderScopeTests(unittest.TestCase):
    """A card whose own folder names carry NO recorder token must NOT inherit a
    token ('833') from an ancestor dir ('ado-833-paypal') or a job folder."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_recscope_")
        # Job folder name itself carries a number that must not be read as a
        # recorder model, plus a recorder-tokened DIT wrapper underneath.
        self.job = os.path.join(self.root, "Nova Scotia 2026")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _audio_segment(self, plan, source):
        """Return the Audio/{recorder}/ segment for the move whose source tree
        contains ``source`` (or is ``source``)."""
        for m in _moves_of_type(plan, "audio"):
            if _is_descendant(source, m["source"]) or _is_descendant(m["source"], source):
                comps = _dest_components(m["destination"])
                if "Audio" in comps:
                    i = comps.index("Audio")
                    if i + 1 < len(comps):
                        return comps[i + 1]
        return None

    def test_recorder_token_not_leaked_from_ancestor(self):
        # Card's own folders (Sound Roll 005 / Card 1) have NO recorder token.
        # The ancestor 'ado-833-paypal' DOES. The Audio/{recorder}/ segment
        # must NOT be '833'.
        card = fx.make_audio_card_no_recorder_token(
            self.job, roll="Sound Roll 005", card_name="Card 1",
            ancestor="ado-833-paypal")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        audio_moves = _moves_of_type(plan, "audio")
        self.assertTrue(audio_moves, "expected the audio card to be planned")
        segment = self._audio_segment(plan, card)
        self.assertIsNotNone(segment, "audio move not found for the card")
        self.assertNotEqual(
            segment, "833",
            "recorder model '833' was leaked from the ancestor "
            "'ado-833-paypal' into the Audio/ segment for a card whose own "
            "name has no recorder token (finding #10)")
        # The safe value is Unknown_Recorder (or a token from the card's OWN
        # name only — there is none here, so it must be Unknown_Recorder).
        self.assertEqual(
            segment, "Unknown_Recorder",
            f"expected Unknown_Recorder for an ancestor-only token, got "
            f"{segment!r}")

    def test_own_name_recorder_token_is_still_honored(self):
        # Sanity / no-over-correction: when the card's OWN folder carries the
        # token ('833 SD1'), it MUST still be used as the recorder model.
        fx.make_audio_card(self.job, recorder="833", roll="Sound Roll 006",
                           date_folder="2026_02_03")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        audio = _moves_of_type(plan, "audio")
        self.assertTrue(audio)
        segs = set()
        for m in audio:
            comps = _dest_components(m["destination"])
            if "Audio" in comps:
                segs.add(comps[comps.index("Audio") + 1])
        self.assertIn("833", segs,
                      "a recorder token in the card's OWN name must be honored")


# ===========================================================================
# (B) Audio walk-up must not engulf video. Findings #11 / #15.
# ===========================================================================

class AudioWalkUpEngulfTests(unittest.TestCase):
    """A reel folder containing an UNDETECTED video clip plus a stray .wav must
    NOT be moved into Audio/ — the irreplaceable video must not be dragged in."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_walkup_")
        self.job = os.path.join(self.root, "ado_5982_paypal")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_reel_with_unknown_video_and_stray_wav_not_audio_move(self):
        reel = fx.make_reel_with_unknown_video_and_stray_wav(
            self.job, folder_name="A001",
            clip_name="A001C001.xyz", wav_name="scratch.wav")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        reel_real = _real(reel)
        # PRIMARY invariant: the reel folder must not be the source of ANY
        # executable move (it would carry the video wherever it goes).
        self.assertNotIn(
            reel_real, _move_sources(plan),
            "reel folder with an undetected video + stray .wav became an "
            "executable move source — the video would be dragged along "
            "(findings #11/#15)")
        # Specifically it must not be an executable AUDIO move source.
        audio_srcs = [_real(m["source"]) for m in _moves_of_type(plan, "audio")]
        self.assertNotIn(
            reel_real, audio_srcs,
            "the audio walk-up engulfed a reel folder containing video")

    def test_bare_mov_no_markers_with_stray_wav_not_audio_move(self):
        # A bare .mov with NO camera markers (no blackmagic-design, no ARRI
        # maker, no cinema name) is undetected too. Same engulf risk.
        reel = os.path.join(self.job, "R002")
        os.makedirs(reel)
        # Non-cinema name + plain quicktime header => no detector claims it.
        with open(os.path.join(reel, "random_take.mov"), "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypqt  " + b"\x00" * 4096)
        fx.drop_stray_wav(reel, name="boom_scratch.wav")

        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        reel_real = _real(reel)
        audio_srcs = [_real(m["source"]) for m in _moves_of_type(plan, "audio")]
        self.assertNotIn(
            reel_real, audio_srcs,
            "a bare-.mov reel folder with a stray .wav was engulfed into "
            "Audio/ (finding #15)")


# ===========================================================================
# (C) Photo card_root scoping. Findings #12 / #41.
# ===========================================================================

class PhotoCardRootScopeTests(unittest.TestCase):
    """A stills card 'B001' with B001/DCIM/100CANON/*.CR2 plus sibling
    B001/notes/ and B001/deliverables/ (non-photo, incl. a video) must NOT have
    B001 (the grandparent) as a photo move source: the non-photo siblings must
    not be swept into Photos/."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_photoscope_")
        self.job = os.path.join(self.root, "ado_5982_paypal")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_photo_move_source_is_dcim_subtree_not_grandparent(self):
        card, dcim = fx.make_photo_card_with_nonphoto_siblings(
            self.job, folder_name="B001",
            siblings=("notes", "deliverables"))
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        grandparent = _real(card)
        photo_srcs = [_real(m["source"]) for m in _moves_of_type(plan, "photo")]

        # PRIMARY invariant: the B001 grandparent must NOT be an executable
        # move source (any type) — moving it engulfs notes/ + deliverables/.
        self.assertNotIn(
            grandparent, _move_sources(plan),
            "the B001 grandparent (with non-photo notes/ + deliverables/) "
            "became an executable move source — its non-photo siblings would "
            "be swept along (findings #12/#41)")

        # The photo move that DOES exist must be scoped to the DCIM-bearing
        # subtree (i.e. at/under B001/DCIM), never the grandparent.
        dcim_real = _real(dcim)
        self.assertTrue(photo_srcs, "the stills must still be moved to Photos/")
        for src in photo_srcs:
            self.assertTrue(
                _is_descendant(src, card),
                f"unexpected photo source outside the card: {src}")
            self.assertTrue(
                _is_descendant(src, dcim) or src == dcim_real,
                f"photo move source must be the DCIM subtree, not a broader "
                f"folder that engulfs siblings: {src}")
            self.assertNotEqual(
                src, grandparent,
                "photo move source equals the B001 grandparent")

    def test_nonphoto_siblings_never_land_in_photos(self):
        # Belt-and-suspenders: no executable move (of any type) may have a
        # destination under Photos/ whose source tree contains the non-photo
        # sibling folders.
        card, _dcim = fx.make_photo_card_with_nonphoto_siblings(
            self.job, folder_name="B001",
            siblings=("notes", "deliverables"))
        notes = os.path.join(card, "notes")
        deliverables = os.path.join(card, "deliverables")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        for m in _executable_moves(plan):
            comps = _dest_components(m["destination"])
            if "Photos" not in comps:
                continue
            src = _real(m["source"])
            for sibling in (notes, deliverables):
                self.assertFalse(
                    _is_descendant(sibling, src),
                    f"non-photo sibling {os.path.basename(sibling)} would be "
                    f"moved under Photos/ via source {src}")


# ===========================================================================
# (D) DNG sequence — motion footage, not stills. Finding #14.
# ===========================================================================

class DngSequenceTests(unittest.TestCase):
    """A numbered *.dng sequence OUTSIDE any DCIM is motion footage (CinemaDNG),
    not stills, so it must NOT be an executable Photos move source. A normal
    DCIM stills card with .cr2 IS still moved to Photos (sanity)."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_dng_")
        self.job = os.path.join(self.root, "ado_5982_paypal")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_dng_sequence_not_a_photos_move(self):
        rollx = fx.make_cinemadng_sequence(self.job, folder_name="RollX",
                                           count=4)
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        rollx_real = _real(rollx)
        photo_srcs = [_real(m["source"]) for m in _moves_of_type(plan, "photo")]
        self.assertNotIn(
            rollx_real, photo_srcs,
            "a numbered DNG motion sequence (CinemaDNG, no DCIM) was treated "
            "as stills and routed into Photos/ (finding #14)")
        # And nothing rooted at RollX may carry a Photos/ destination.
        for m in _executable_moves(plan):
            if _is_descendant(m["source"], rollx) and "Photos" in _dest_components(m["destination"]):
                self.fail(f"DNG sequence routed into Photos/: {m['destination']}")

    def test_normal_dcim_stills_still_move_to_photos(self):
        # Sanity: the gate must not over-block real stills.
        stills = fx.make_photo_card(self.job, folder_name="StillsCard",
                                    ext=".cr2")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        photo_moves = _moves_of_type(plan, "photo")
        self.assertTrue(photo_moves, "a real DCIM stills card must move to Photos/")
        dests = [_dest_components(m["destination"]) for m in photo_moves]
        self.assertTrue(
            any("Photos" in comps for comps in dests),
            "DCIM stills must be routed under Photos/")
        # And the source must be the stills card.
        srcs = [_real(m["source"]) for m in photo_moves]
        self.assertIn(_real(stills), srcs)


# ===========================================================================
# (E) MP3 companion attribution. Findings #13 / #42.
# ===========================================================================

class Mp3CompanionAttributionTests(unittest.TestCase):
    """Two recorder cards with DISTINCT tokens (833 + Nomad) share one date,
    plus an all-MP3 companion folder. The companion must go to the RIGHT
    recorder (stem match), never silently to whichever sorts first."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_mp3_")
        self.job = os.path.join(self.root, "ado_5982_paypal")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _recorder_segment(self, plan, source):
        for m in _moves_of_type(plan, "audio"):
            if _real(m["source"]) == _real(source):
                comps = _dest_components(m["destination"])
                if "Audio" in comps:
                    i = comps.index("Audio")
                    if i + 1 < len(comps):
                        return comps[i + 1]
        return None

    def test_matching_stems_companion_goes_to_correct_recorder(self):
        # 833 card's WAV stems == companion MP3 stems => companion belongs to
        # 833, NOT the other recorder. (Primary spec form for E.)
        #
        # The WRONG recorder ('633') is placed in a roll that sorts/iterates
        # FIRST and its stems do NOT match the companion, so a date-only or
        # whichever-sorts-first heuristic would mis-attribute to 633. Only true
        # stem-matching yields the correct '833' — making the assertion a real
        # discriminator of the spec, not a date-luck pass.
        fx.make_audio_card_custom_stems(
            self.job, recorder="633", roll="Sound Roll 001",
            date_folder="2026_02_03", stems=("A_001", "A_002"))
        fx.make_audio_card_custom_stems(
            self.job, recorder="833", roll="Sound Roll 002",
            date_folder="2026_02_03", stems=("MixPre_001", "MixPre_002"))
        companion = fx.make_mp3_companion_matching(
            self.job, date_folder="2026_02_03", name="MP3_BACKUP",
            stems=("MixPre_001", "MixPre_002"))

        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        seg = self._recorder_segment(plan, companion)
        self.assertIsNotNone(seg, "MP3 companion was not planned as an audio move")
        self.assertEqual(
            seg, "833",
            f"MP3 companion (stems match the 833 card) was attributed to "
            f"{seg!r} instead of 833 (findings #13/#42)")
        self.assertNotEqual(
            seg, "633",
            "MP3 companion was misrouted to the wrong (first-iterating, "
            "non-matching) recorder 633")

    def test_ambiguous_companion_not_attributed_to_wrong_recorder(self):
        # Companion stems match NEITHER recorder. Two recorders share the date,
        # so a date-only heuristic guesses one (wrong). SAFE behavior: an
        # ambiguous all-MP3 folder must NOT be attributed to a specific
        # recorder — it lands under Unknown_Recorder. (Weaker spec form for E.)
        fx.make_audio_card_custom_stems(
            self.job, recorder="833", roll="Sound Roll 001",
            date_folder="2026_02_03", stems=("A_001", "A_002"))
        fx.make_audio_card_custom_stems(
            self.job, recorder="Nomad", roll="Sound Roll 002",
            date_folder="2026_02_03", stems=("B_001", "B_002"))
        companion = fx.make_mp3_companion_matching(
            self.job, date_folder="2026_02_03", name="MP3_BACKUP",
            stems=("Z_999", "Z_998"))  # matches neither recorder

        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        seg = self._recorder_segment(plan, companion)
        self.assertIsNotNone(seg, "MP3 companion was not planned as an audio move")
        self.assertEqual(
            seg, "Unknown_Recorder",
            f"an AMBIGUOUS all-MP3 companion (stems match neither of two "
            f"same-date recorders) was confidently attributed to {seg!r} — it "
            f"must land under Unknown_Recorder, not a guessed recorder "
            f"(findings #13/#42)")


# ===========================================================================
# (F) Unclassified media must never be swept. Finding #15.
# ===========================================================================

class UnclassifiedMediaTests(unittest.TestCase):
    """A folder containing only an unknown video-like extension ('.xyz') must
    NOT be an executable move source under Audio/ or Photos/ — it must be
    surfaced/blocked or simply left, never swept."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_unkmedia_")
        self.job = os.path.join(self.root, "ado_5982_paypal")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_unknown_only_folder_not_swept_into_audio_or_photos(self):
        mystery = fx.make_unknown_media_only_folder(
            self.job, folder_name="MysteryCard", clip_name="clip001.xyz")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        mystery_real = _real(mystery)
        for m in _executable_moves(plan):
            if m.get("media_type") in ("audio", "photo"):
                self.assertFalse(
                    _is_descendant(mystery, m["source"]),
                    f"unknown-media folder was swept into "
                    f"{m['media_type']}/ via source {m['source']} (finding #15)")
        # And the folder itself must not be an executable move source at all.
        self.assertNotIn(
            mystery_real, _move_sources(plan),
            "an unclassified-media folder became an executable move source")

    def test_unknown_media_alongside_real_audio_is_isolated(self):
        # A real audio card AND a separate unknown-media folder under the same
        # job: the audio card moves, the unknown folder is left alone — the
        # audio walk-up must not reach across into the unknown folder.
        fx.make_audio_card(self.job, recorder="833", roll="Sound Roll 003",
                           date_folder="2026_02_03")
        mystery = fx.make_unknown_media_only_folder(
            self.job, folder_name="MysteryCard", clip_name="clip002.xyz")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        # The real audio card is planned (sanity).
        self.assertTrue(_moves_of_type(plan, "audio"),
                        "the real audio card should be planned")
        # The unknown folder is untouched by any executable move.
        for src in _move_sources(plan):
            self.assertFalse(
                _is_descendant(mystery, src) or _is_descendant(src, mystery),
                f"the unknown-media folder overlapped an executable move "
                f"source {src}")


# ===========================================================================
# (G) Rename merge guard — two distinct offloads must not silently merge.
#     Findings #36 / #70.
# ===========================================================================

class RenameMergeGuardTests(unittest.TestCase):
    """Two distinct offloads that would both clean to the same card_id /
    destination must NOT both map to the SAME executable destination (no silent
    merge): either distinct executable destinations, or the collision is
    blocked/surfaced."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_merge_")
        self.job = os.path.join(self.root, "ado_5982_paypal")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_two_A_C400_offloads_do_not_silently_merge(self):
        # Two 'A_C400' folders from DIFFERENT parents. The DIT-name cleaner
        # rewrites both to the card_id (A001), so both WANT the same dest.
        p1 = os.path.join(self.job, "Offload1")
        p2 = os.path.join(self.job, "Offload2")
        os.makedirs(p1)
        os.makedirs(p2)
        fx.make_canon_crm_card(p1, reel="A001", model="C400",
                               folder_name="A_C400", embed_date="260203")
        fx.make_canon_crm_card(p2, reel="A001", model="C400",
                               folder_name="A_C400", embed_date="260203")

        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 2, "expected two distinct offloads")
        plan = build_reorganize_plan(self.job, cards)

        video = _moves_of_type(plan, "video")
        dests = [os.path.normpath(m["destination"]) for m in video]
        # Case-insensitive dest comparison (macOS volumes).
        norm = [os.path.normcase(d) for d in dests]

        blocked = _plan_field(plan, "blocked", []) or []
        review = _plan_field(plan, "needs_review", []) or []
        conflicts = _plan_field(plan, "conflicts", []) or []
        gated = bool(blocked) or bool(review) or bool(conflicts)

        # PRIMARY invariant: the two distinct offloads must NOT both execute
        # into the SAME destination.
        no_dupe_dest = len(norm) == len(set(norm))
        self.assertTrue(
            no_dupe_dest,
            f"two distinct offloads silently mapped to the SAME executable "
            f"destination (merge): {dests}")
        # If they are NOT distinct executable moves, the collision must be
        # surfaced (blocked / needs_review / conflicts) rather than dropped
        # silently.
        if len(video) < 2:
            self.assertTrue(
                gated,
                "a colliding offload was dropped from the plan without being "
                "surfaced in blocked/needs_review/conflicts (findings #36/#70)")

    def test_distinct_reels_get_distinct_destinations(self):
        # Sanity / no-over-block: two offloads with DIFFERENT reels (A001 vs
        # B001) are not a collision and must both be executable, to distinct
        # destinations.
        p1 = os.path.join(self.job, "Offload1")
        p2 = os.path.join(self.job, "Offload2")
        os.makedirs(p1)
        os.makedirs(p2)
        fx.make_canon_crm_card(p1, reel="A001", model="C400",
                               folder_name="CanonA001", embed_date="260203")
        fx.make_canon_crm_card(p2, reel="B001", model="C400",
                               folder_name="CanonB001", embed_date="260203")
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 2)
        plan = build_reorganize_plan(self.job, cards)
        video = _moves_of_type(plan, "video")
        dests = [os.path.normcase(os.path.normpath(m["destination"]))
                 for m in video]
        self.assertEqual(len(video), 2,
                         "two distinct-reel offloads should both be executable")
        self.assertEqual(len(dests), len(set(dests)),
                         "distinct reels must produce distinct destinations")


# ===========================================================================
# (HOLE 1) Subtree-purity verdict descends into *_Proxy and hidden (dot)
#          subdirs, so video hidden there disqualifies an audio/photo walk-up.
#          (CRITICAL — independent-audit data-loss fix.)
# ===========================================================================

class SubtreePurityHiddenVideoTests(unittest.TestCase):
    """A wholesale os.rename of an adopted audio/photo card_root moves EVERY
    subdir — including ``*_Proxy`` and hidden (dot) dirs. So a real video stashed
    in a sibling ``footage_Proxy/`` or a hidden ``B001/.scratch/`` MUST disqualify
    the move; otherwise it is silently swept into Audio/ or Photos/. The purity
    verdict must descend into those dirs (not prune them).

    Primary invariant: the folder is NOT the source of any executable move
    (``_move_sources``); secondarily it is surfaced in ``plan.blocked`` (or the
    move is scoped down to the legitimately media-bearing subtree)."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_hole1_")
        self.job = os.path.join(self.root, "ado_5982_paypal")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    # --- (1) audio reel + stray .wav + sibling *_Proxy/ holding real video ---

    def test_audio_reel_with_proxy_sibling_video_not_moved(self):
        reel = fx.make_audio_card_with_proxy_sibling(
            self.job, folder_name="A001", wav_name="scratch.wav",
            proxy_dir="footage_Proxy", proxy_clip="A001C001_proxy.mov")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        reel_real = _real(reel)
        # PRIMARY invariant: the reel folder must not be the source of ANY
        # executable move — moving it would sweep footage_Proxy/*.mov into Audio/.
        self.assertNotIn(
            reel_real, _move_sources(plan),
            "an audio reel folder with a sibling footage_Proxy/ holding real "
            "video became an executable move source — the hidden video would "
            "be swept into Audio/ (HOLE 1: purity verdict must descend into "
            "*_Proxy dirs)")
        # Specifically not an executable AUDIO move source.
        audio_srcs = [_real(m["source"]) for m in _moves_of_type(plan, "audio")]
        self.assertNotIn(reel_real, audio_srcs,
                         "audio walk-up adopted a reel hiding video in a "
                         "*_Proxy sibling")
        # SECONDARY: it should be surfaced as blocked so the user sees it.
        self.assertIn(
            reel_real, _blocked_sources(plan),
            "the impure audio reel should be surfaced in plan.blocked")

    def test_video_in_proxy_sibling_never_lands_in_audio(self):
        # Belt-and-suspenders: no executable move whose source tree contains the
        # footage_Proxy video may have a destination under Audio/.
        reel = fx.make_audio_card_with_proxy_sibling(
            self.job, folder_name="A001",
            proxy_dir="footage_Proxy", proxy_clip="A001C001_proxy.mov")
        proxy_video = os.path.join(reel, "footage_Proxy")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        for m in _executable_moves(plan):
            if "Audio" in _dest_components(m["destination"]):
                self.assertFalse(
                    _is_descendant(proxy_video, _real(m["source"])),
                    f"footage_Proxy video would ride into Audio/ via "
                    f"{m['source']}")

    # --- (2) stills B001/DCIM + hidden B001/.scratch/MOV_001.mov ---

    def test_photo_card_with_hidden_video_scopes_to_dcim_not_grandparent(self):
        card, dcim = fx.make_photo_card_with_hidden_video(
            self.job, folder_name="B001",
            hidden_dir=".scratch", hidden_clip="MOV_001.mov")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        grandparent = _real(card)
        # PRIMARY invariant: the B001 grandparent (holding the hidden video)
        # must NOT be an executable move source of any type.
        self.assertNotIn(
            grandparent, _move_sources(plan),
            "the B001 grandparent (with a hidden .scratch/ video) became an "
            "executable move source — the hidden video would be swept into "
            "Photos/ (HOLE 1: climb decision must see hidden sibling dirs)")

        # The photo move that DOES exist must be scoped at/under B001/DCIM.
        dcim_real = _real(dcim)
        photo_srcs = [_real(m["source"]) for m in _moves_of_type(plan, "photo")]
        for src in photo_srcs:
            self.assertNotEqual(
                src, grandparent,
                "photo move source equals the B001 grandparent")
            self.assertTrue(
                _is_descendant(src, dcim) or src == dcim_real,
                f"photo move source must be scoped to the DCIM subtree, not a "
                f"broader folder that engulfs the hidden video: {src}")

    def test_hidden_video_never_lands_in_photos(self):
        # No executable move whose source tree contains the hidden .scratch
        # video may target a Photos/ destination.
        card, _dcim = fx.make_photo_card_with_hidden_video(
            self.job, folder_name="B001",
            hidden_dir=".scratch", hidden_clip="MOV_001.mov")
        hidden_video_dir = os.path.join(card, ".scratch")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        for m in _executable_moves(plan):
            if "Photos" in _dest_components(m["destination"]):
                self.assertFalse(
                    _is_descendant(hidden_video_dir, _real(m["source"])),
                    f"hidden .scratch video would ride into Photos/ via "
                    f"{m['source']}")


# ===========================================================================
# (HOLE 2) A .dng file NOT under a /DCIM/ ancestor is surfaced as unclassified
#          ("unclassified-media: dng-sequence") instead of silently dropped.
# ===========================================================================

class BareDngSequenceSurfacedTests(unittest.TestCase):
    """A bare numbered *.dng sequence outside DCIM is CinemaDNG / drone raw
    motion, not stills. Such a folder with no DCIM and no companion file used to
    fall out of the pipeline entirely (no photo move, no video card, no
    surfacing). It must now be surfaced in ``plan.blocked`` with a dng/unclassified
    reason, and must NOT be an executable Photos move."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_hole2_")
        self.job = os.path.join(self.root, "ado_5982_paypal")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_bare_dng_sequence_is_surfaced_blocked_not_dropped(self):
        rollx = fx.make_cinemadng_sequence(self.job, folder_name="RollX",
                                           count=4)
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        rollx_real = _real(rollx)
        # PRIMARY: it must be SURFACED in plan.blocked (not silently dropped).
        self.assertIn(
            rollx_real, _blocked_sources(plan),
            "a bare .dng sequence (no DCIM, no companion) was not surfaced in "
            "plan.blocked — it silently dropped out of the pipeline (HOLE 2)")
        # The blocked reason must reference dng / unclassified.
        blocked = _plan_field(plan, "blocked", []) or []
        reason = None
        for b in blocked:
            src = b.get("source") if isinstance(b, dict) else getattr(b, "source", None)
            if src and _real(src) == rollx_real:
                reason = (b.get("reason") if isinstance(b, dict)
                          else getattr(b, "reason", "")) or ""
                break
        self.assertIsNotNone(reason, "blocked entry for RollX not found")
        self.assertTrue(
            "dng" in reason.lower() or "unclassified" in reason.lower(),
            f"blocked reason should mention dng/unclassified, got {reason!r}")

        # And it must NOT be an executable Photos move (it's motion, not stills).
        photo_srcs = [_real(m["source"]) for m in _moves_of_type(plan, "photo")]
        self.assertNotIn(
            rollx_real, photo_srcs,
            "a bare .dng motion sequence was routed into Photos/ as stills")
        # Nothing rooted at RollX may carry a Photos/ destination.
        for m in _executable_moves(plan):
            if _is_descendant(m["source"], rollx) and \
                    "Photos" in _dest_components(m["destination"]):
                self.fail(f"DNG sequence routed into Photos/: {m['destination']}")

    def test_real_dcim_dng_stills_still_move_to_photos(self):
        # Sanity / no-over-block: a .dng INSIDE a DCIM structure is a legitimate
        # still and must still move to Photos/, never get blocked.
        card = fx.make_photo_card(self.job, folder_name="StillsCard",
                                  ext=".dng")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)

        card_real = _real(card)
        # Not blocked.
        self.assertNotIn(card_real, _blocked_sources(plan),
                         "a DCIM .dng stills card was wrongly blocked")
        # Moved to Photos/ (source at/under the stills card).
        photo_moves = _moves_of_type(plan, "photo")
        self.assertTrue(photo_moves, "DCIM .dng stills must move to Photos/")
        self.assertTrue(
            any("Photos" in _dest_components(m["destination"])
                and _is_descendant(m["source"], card)
                for m in photo_moves),
            "DCIM .dng stills were not routed under Photos/")


if __name__ == "__main__":
    unittest.main()
