"""
Phase 4 regression tests — proxy-folder scoping + scan robustness.

These guard the behaviors that just landed in resolve_proxy_transcode.py:

  * derive_proxy_dir() / _proxy_base_dir() / _assign_proxy_dirs() give each
    offload whose proxy FILENAMES overlap another offload's its OWN
    card/offload-scoped _Proxy folder, so colliding offloads can never collapse
    into one proxy folder (#24 #46 #49). Offloads with disjoint filenames
    share the flat per-camera folder (DisjointStemFlatSharingTests).
  * cleanup_partial_proxies() is card-scoped on two axes (folder + stem), so a
    partial cleanup of one card can never delete another card's proxies (#24).
  * proxy "complete" requires a real, non-trivially-sized file (>= _MIN_PROXY_BYTES)
    for EVERY clip; a zero-byte/stray file cannot mark a card complete and skip
    its footage (#48). A loose RED offload (no .RDC) whose proxy is named after
    the on-disk first-segment stem is still detected as complete (#77).
  * scan_input_folder() uses os.walk(onerror=...) so an unreadable subtree is
    SURFACED (get_scan_warnings / preflight warnings) instead of silently
    dropping media from the proxy set (#47).

Nothing here touches real media: every test builds a fake card tree of tiny
stub files in a tempfile.mkdtemp() tree and removes it in tearDown.
"""

import inspect
import os
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
import resolve_proxy_transcode as engine
from resolve_proxy_transcode import (
    CardInfo,
    MediaClip,
    scan_input_folder,
    derive_proxy_dir,
    build_timeline_specs,
    cleanup_partial_proxies,
    run_preflight_checks,
    get_scan_warnings,
)
from tests import fixtures as fx


def _real(path):
    return os.path.normpath(os.path.realpath(path))


def _nested(a, b):
    """True if either realpath is at/under the other (a collision-ish hazard)."""
    ra, rb = _real(a), _real(b)
    return ra == rb or ra.startswith(rb + os.sep) or rb.startswith(ra + os.sep)


# ===========================================================================
# (1) #24/#46/#49 — per-card proxy scoping: distinct offloads, distinct dirs
# ===========================================================================

class PerCardProxyScopingTests(unittest.TestCase):
    """Two distinct offloads that share a camera-type folder (and reel) must get
    DISTINCT, card/offload-scoped proxy folders — they must not collapse into
    one shared _Proxy folder where proxies would overwrite each other."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_proxyscope_")
        self.videos = os.path.join(self.root, "Videos", "FX6")
        os.makedirs(self.videos)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_two_offloads_get_distinct_proxy_dirs(self):
        # Two Sony offloads, same reel A001, distinct day folders, under the
        # shared camera-type folder Videos/FX6.
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day1")
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day2")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 2,
                         "expected two distinct Sony offloads to scan as two cards")
        a, b = cards

        # derive_proxy_dir must differ for the two distinct offloads.
        da, db = derive_proxy_dir(a), derive_proxy_dir(b)
        self.assertNotEqual(
            _real(da), _real(db),
            f"two distinct offloads collapsed to ONE proxy folder: {da}")

        # The disambiguation subfolder is what makes them distinct, and at least
        # one must carry one (the base FX6_Proxy folder is shared).
        self.assertTrue(
            a.proxy_subfolder or b.proxy_subfolder,
            "neither colliding offload got a disambiguation subfolder")
        self.assertNotEqual(
            (a.proxy_subfolder, _real(da)), (b.proxy_subfolder, _real(db)),
            "offloads did not get distinct proxy_subfolder/dir")

        # Both proxy dirs share the camera-type base but are scoped under it
        # (i.e. one is not a parent of the other).
        self.assertFalse(
            _real(da).startswith(_real(db) + os.sep)
            or _real(db).startswith(_real(da) + os.sep),
            "one offload's proxy dir nests inside the other's")

    def test_card_proxy_folder_differs_after_scan(self):
        # When both proxy folders actually exist on disk with proxies,
        # _detect_existing_proxies (run inside scan) sets card.proxy_folder to
        # the card's OWN derived dir — and the two must differ.
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day1")
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day2")
        cards = scan_input_folder(self.root)
        a, b = cards
        stem = Path(a.clips[0].filename).stem  # same display stem on both
        fx.write_proxy_file(derive_proxy_dir(a), stem)
        fx.write_proxy_file(derive_proxy_dir(b), stem)

        # Re-detect so proxy_folder is populated from on-disk folders.
        engine._detect_existing_proxies(cards, Path(self.root))
        self.assertIsNotNone(a.proxy_folder)
        self.assertIsNotNone(b.proxy_folder)
        self.assertNotEqual(
            _real(a.proxy_folder), _real(b.proxy_folder),
            "two distinct offloads share one card.proxy_folder — a partial "
            "cleanup of one would delete the other's proxies (#24)")


# ===========================================================================
# (1b) collision-aware scoping: cards with DISJOINT proxy filenames share one
#   flat per-camera _Proxy folder (no needless per-card subfolders)
# ===========================================================================

class DisjointStemFlatSharingTests(unittest.TestCase):
    """Two cards under one camera-type folder whose proxy filenames are fully
    disjoint (reel embedded in every clip name — the ARRI/Sony/Canon norm) must
    share the flat `{Camera}_Proxy` folder with NO per-card subfolders. Stem
    disjointness means renders cannot overwrite each other and stem-scoped
    cleanup/detection cannot cross cards, so splitting them into subfolders
    (e.g. AlexaMini_Proxy/C001R3HC_1) was needless structure."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_flatshare_")
        self.videos = os.path.join(self.root, "Videos", "FX6")
        os.makedirs(self.videos)
        self.custom = tempfile.mkdtemp(prefix="ptx_flatshareout_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.custom, ignore_errors=True)

    def _two_disjoint_cards(self):
        # Different reels → every clip filename differs between the cards.
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day1")
        fx.make_sony_offload(self.videos, reel="B001", model="ILME-FX6",
                             folder_name="B001_day1")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 2)
        return cards

    def test_disjoint_cards_share_one_flat_folder(self):
        a, b = self._two_disjoint_cards()
        da, db = derive_proxy_dir(a), derive_proxy_dir(b)
        self.assertIsNone(a.proxy_subfolder,
                          f"disjoint-stem card got a needless subfolder: "
                          f"{a.proxy_subfolder!r}")
        self.assertIsNone(b.proxy_subfolder,
                          f"disjoint-stem card got a needless subfolder: "
                          f"{b.proxy_subfolder!r}")
        self.assertEqual(_real(da), _real(db),
                         "disjoint-stem cards should share ONE flat folder")
        self.assertEqual(Path(da).name, "FX6_Proxy",
                         "shared folder should be the flat per-camera _Proxy")

    def test_detection_stays_per_card_in_shared_flat_folder(self):
        # Card A fully proxied in the SHARED flat folder; card B not. Detection
        # must mark A complete without B inheriting A's files.
        a, b = self._two_disjoint_cards()
        for clip in a.clips:
            fx.write_proxy_file(derive_proxy_dir(a), Path(clip.filename).stem)
        engine._detect_existing_proxies([a, b], Path(self.root))
        self.assertEqual(a.proxy_status, "complete",
                         "card A's proxies in the shared flat folder were not "
                         "detected as complete")
        self.assertEqual(b.proxy_status, "none",
                         "card B wrongly matched card A's proxies")

    def test_custom_root_disjoint_cards_share_one_flat_folder(self):
        # Same-leaf FX6 folders from different days: in custom_root they share
        # {base}/FX6_Proxy — allowed, because their filenames are disjoint.
        v2 = os.path.join(self.root, "day2", "Videos", "FX6")
        os.makedirs(v2)
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_d1")
        fx.make_sony_offload(v2, reel="B001", model="ILME-FX6",
                             folder_name="B001_d2")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 2)
        engine._assign_proxy_dirs(cards, output_mode="custom_root",
                                  output_base=self.custom)
        a, b = cards
        da = derive_proxy_dir(a, "custom_root", self.custom)
        db = derive_proxy_dir(b, "custom_root", self.custom)
        self.assertIsNone(a.proxy_subfolder)
        self.assertIsNone(b.proxy_subfolder)
        self.assertEqual(_real(da), _real(db))
        self.assertTrue(_real(da).startswith(_real(self.custom)))

    def test_finalize_specs_share_flat_folder(self):
        # Render-side twin must agree: both specs resolve to the SAME flat dir.
        cards = self._two_disjoint_cards()
        specs = build_timeline_specs(cards, "sibling", "")
        engine._finalize_spec_proxy_dirs(specs, "sibling", "")
        dirs = {_real(s.proxy_dir) for s in specs}
        self.assertEqual(len(dirs), 1,
                         f"render-side dirs did not collapse to one flat "
                         f"folder: {dirs}")
        self.assertIsNone(specs[0].proxy_subfolder)

    def test_mixed_group_only_colliding_cards_get_subfolders(self):
        # Three cards in one camera folder: two share reel A001 (collide), one
        # is reel B001 (disjoint). Only the colliding pair gets subfolders.
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day1")
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day2")
        fx.make_sony_offload(self.videos, reel="B001", model="ILME-FX6",
                             folder_name="B001_day1")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 3)
        by_reel = {}
        for c in cards:
            by_reel.setdefault(c.card_id, []).append(c)
        colliders = by_reel["A001"]
        loner = by_reel["B001"][0]
        self.assertEqual(len(colliders), 2)
        self.assertIsNone(loner.proxy_subfolder,
                          "disjoint card was dragged into subfoldering by an "
                          "unrelated collision in the same folder")
        self.assertTrue(colliders[0].proxy_subfolder and
                        colliders[1].proxy_subfolder,
                        "colliding same-reel cards must still be separated")
        dirs = {_real(derive_proxy_dir(c)) for c in cards}
        self.assertEqual(len(dirs), 3, "expected loner flat + two subfolders")


# ===========================================================================
# (1c) camera clock skew: source mtimes ahead of the machine clock must not
#   mark freshly rendered proxies stale (endless-re-render bug)
# ===========================================================================

class ClockSkewStalenessTests(unittest.TestCase):
    """The staleness gate rejects a proxy whose mtime is older than its source.
    Camera clocks are routinely hours off the machine clock (unset timezone,
    home-timezone cameras), so camera-written source mtimes can LEAD the wall
    clock — observed on a real FX3 card whose clips were stamped hours in the
    future, making every same-day proxy read 'stale' and re-render on every
    run. The gate must tolerate bounded skew and ignore future source mtimes,
    while still rejecting genuinely old strays."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_skew_")
        self.videos = os.path.join(self.root, "Videos", "FX6")
        os.makedirs(self.videos)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _card_with_proxies(self, src_offset_sec, proxy_offset_sec,
                           proxy_size=9 * 1024):
        """One Sony card, one clip; source and proxy mtimes set to
        now + the given offsets (negative = past)."""
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day1")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        now = time.time()
        for clip in card.clips:
            os.utime(clip.path, (now + src_offset_sec, now + src_offset_sec))
        for clip in card.clips:
            p = fx.write_proxy_file(derive_proxy_dir(card),
                                    Path(clip.filename).stem,
                                    size_bytes=proxy_size)
            os.utime(p, (now + proxy_offset_sec, now + proxy_offset_sec))
        engine._detect_existing_proxies([card], Path(self.root))
        return card

    def test_future_source_mtime_does_not_stale_fresh_proxy(self):
        # The real-world FX3 repro: sources stamped ~4h in the FUTURE by the
        # camera clock, proxies rendered minutes ago. Must be complete.
        card = self._card_with_proxies(src_offset_sec=4 * 3600,
                                       proxy_offset_sec=-60)
        self.assertEqual(
            card.proxy_status, "complete",
            "future-stamped sources marked a freshly rendered proxy stale — "
            "the card would needlessly re-render on every run")

    def test_past_skew_within_tolerance_is_accepted(self):
        # Tomorrow's version of the same card: source mtimes now in the past
        # but still AHEAD of the proxy render time by a few hours of camera
        # clock skew. Must stay complete once wall time passes the source
        # mtimes, not flip back to re-rendering.
        card = self._card_with_proxies(src_offset_sec=-1 * 3600,
                                       proxy_offset_sec=-5 * 3600)
        self.assertEqual(
            card.proxy_status, "complete",
            "a few hours of camera clock skew (proxy predating source) was "
            "treated as staleness")

    def test_genuinely_stale_proxy_still_rejected(self):
        # A stray same-name proxy DAYS older than the source (re-offloaded /
        # reshot footage) must still be caught by the gate.
        card = self._card_with_proxies(src_offset_sec=-1 * 3600,
                                       proxy_offset_sec=-3 * 24 * 3600)
        self.assertEqual(
            card.proxy_status, "partial",
            "a proxy 3 days older than its source was accepted — a stale "
            "stray could mask footage (#48/HOLE 5)")
        self.assertEqual(card.proxied_count, 0)

    def test_future_source_mtime_keeps_size_gate(self):
        # Skipping the mtime comparison for unreliable clocks must NOT skip
        # the size gate: a sub-threshold file still cannot mark the card
        # complete.
        card = self._card_with_proxies(src_offset_sec=4 * 3600,
                                       proxy_offset_sec=-60,
                                       proxy_size=1024)
        self.assertEqual(
            card.proxy_status, "partial",
            "a truncated proxy was accepted just because the source mtime "
            "was unreliable")
        self.assertEqual(card.proxied_count, 0)


# ===========================================================================
# (2) #24 — cleanup safety: cleanup of one card never touches another's proxies
# ===========================================================================

class CleanupScopingTests(unittest.TestCase):
    """cleanup_partial_proxies on a partial card must delete ONLY files inside
    that card's own proxy_folder. An identically-named proxy belonging to a
    different offload (in its own distinct folder) must survive."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_cleanup_")
        self.videos = os.path.join(self.root, "Videos", "FX6")
        os.makedirs(self.videos)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _build(self):
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day1")
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day2")
        cards = scan_input_folder(self.root)
        a, b = cards
        stem = Path(a.clips[0].filename).stem  # identical proxy name on both
        file_a = fx.write_proxy_file(derive_proxy_dir(a), stem)
        file_b = fx.write_proxy_file(derive_proxy_dir(b), stem)
        # Populate card.proxy_folder / status from on-disk state.
        engine._detect_existing_proxies(cards, Path(self.root))
        return a, b, file_a, file_b

    def test_cleanup_of_one_card_preserves_the_other(self):
        a, b, file_a, file_b = self._build()
        # Force card A to partial and clean it.
        a.proxy_status = "partial"
        deleted = cleanup_partial_proxies(a)

        self.assertGreaterEqual(deleted, 1, "card A's own proxy should be deleted")
        self.assertFalse(os.path.exists(file_a),
                         "card A's partial proxy was not cleaned")
        self.assertTrue(
            os.path.exists(file_b),
            "cleanup of card A deleted card B's identically-named proxy in a "
            "DIFFERENT folder (#24 cross-card cleanup hazard)")

    def test_cleanup_only_touches_target_card_folder(self):
        a, b, file_a, file_b = self._build()
        a.proxy_status = "partial"
        target_dir = _real(a.proxy_folder)
        other_dir = _real(b.proxy_folder)
        self.assertNotEqual(target_dir, other_dir)

        cleanup_partial_proxies(a)

        # Card B's folder must be entirely untouched (its proxy still present).
        remaining_b = [p.name for p in Path(other_dir).iterdir()] \
            if os.path.isdir(other_dir) else []
        self.assertIn(Path(file_b).name, remaining_b,
                      "cleanup reached outside the target card's proxy folder")

    def test_cleanup_is_noop_when_not_partial(self):
        # Defensive: cleanup must do nothing for a non-partial card even if a
        # proxy folder exists (it is gated on proxy_status == 'partial').
        a, b, file_a, file_b = self._build()
        a.proxy_status = "complete"
        deleted = cleanup_partial_proxies(a)
        self.assertEqual(deleted, 0)
        self.assertTrue(os.path.exists(file_a),
                        "cleanup deleted a complete card's proxies")


# ===========================================================================
# (3) #48 — status sanity: zero-byte proxy must not mark a card complete
# ===========================================================================

class ProxyStatusSizeTests(unittest.TestCase):
    """A card is 'complete' only when EVERY clip has a real, non-trivially-sized
    proxy. A zero-byte (or stray) proxy must yield 'partial', never 'complete',
    so the card is re-rendered instead of being wrongly skipped."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_status_")
        self.videos = os.path.join(self.root, "Videos", "C400")
        os.makedirs(self.videos)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _two_clip_card(self):
        fx.make_canon_crm_multiclip_card(
            self.videos, reel="A001", model="C400", folder_name="CanonA001",
            clips=[("C001", "260203"), ("C002", "260203")])
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card.clip_count, 2)
        return cards, card

    def test_zero_byte_proxy_yields_partial_not_complete(self):
        cards, card = self._two_clip_card()
        pdir = derive_proxy_dir(card)
        stems = [Path(c.filename).stem for c in card.clips]
        fx.write_proxy_file(pdir, stems[0], size_bytes=9 * 1024)  # good
        fx.write_proxy_file(pdir, stems[1], size_bytes=0)         # zero-byte

        engine._detect_existing_proxies(cards, Path(self.root))
        self.assertEqual(
            card.proxy_status, "partial",
            "a zero-byte proxy wrongly counted toward 'complete' — the card "
            "would be skipped and its footage left un-proxied (#48)")
        self.assertNotEqual(card.proxy_status, "complete")

    def test_all_usable_proxies_yield_complete(self):
        # Positive case: every clip has a >= 8KB proxy → complete.
        cards, card = self._two_clip_card()
        pdir = derive_proxy_dir(card)
        for c in card.clips:
            fx.write_proxy_file(pdir, Path(c.filename).stem, size_bytes=9 * 1024)

        engine._detect_existing_proxies(cards, Path(self.root))
        self.assertEqual(
            card.proxy_status, "complete",
            "a fully, usably proxied card was not detected as complete")
        self.assertTrue(card.already_proxied)
        self.assertEqual(card.proxied_count, card.clip_count)

    def test_min_proxy_bytes_threshold_is_enforced(self):
        # A proxy 1 byte below the threshold is NOT usable → partial.
        cards, card = self._two_clip_card()
        pdir = derive_proxy_dir(card)
        stems = [Path(c.filename).stem for c in card.clips]
        fx.write_proxy_file(pdir, stems[0], size_bytes=engine._MIN_PROXY_BYTES)
        fx.write_proxy_file(pdir, stems[1],
                            size_bytes=engine._MIN_PROXY_BYTES - 1)

        engine._detect_existing_proxies(cards, Path(self.root))
        self.assertEqual(card.proxy_status, "partial",
                         "a sub-threshold proxy was treated as usable (#48)")


# ===========================================================================
# (4) #77 — loose RED (no .RDC): proxy named after first-segment stem
# ===========================================================================

class LooseRedProxyTests(unittest.TestCase):
    """A RED offload without a .RDC wrapper makes Resolve name the proxy after
    the on-disk first-segment stem (..._001.mov). That proxy must be accepted as
    complete, not needlessly re-rendered every run."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_loosered_")
        self.videos = os.path.join(self.root, "Videos", "KOMODO")
        os.makedirs(self.videos)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_loose_red_first_segment_proxy_is_complete(self):
        fx.make_loose_red_card(self.videos, reel="A001", folder_name="A001")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card.clip_count, 1)

        # Proxy named after the ORIGINAL first-segment on-disk stem.
        first_segment_stem = Path(card.clips[0].path).stem  # A001_C001_0101AB_001
        self.assertTrue(first_segment_stem.endswith("_001"))
        fx.write_proxy_file(derive_proxy_dir(card), first_segment_stem)

        engine._detect_existing_proxies(cards, Path(self.root))
        self.assertEqual(
            card.proxy_status, "complete",
            "a loose-RED proxy named after the first-segment stem was not "
            "detected — the card would be needlessly re-rendered (#77)")
        self.assertEqual(card.proxied_count, card.clip_count)

    def test_loose_red_display_stem_proxy_also_complete(self):
        # The segment-stripped display stem must ALSO be accepted (canonical
        # naming), so detection works regardless of which stem Resolve used.
        fx.make_loose_red_card(self.videos, reel="A001", folder_name="A001")
        cards = scan_input_folder(self.root)
        card = cards[0]
        display_stem = Path(card.clips[0].filename).stem  # A001_C001_0101AB
        self.assertFalse(display_stem.endswith("_001"))
        fx.write_proxy_file(derive_proxy_dir(card), display_stem)

        engine._detect_existing_proxies(cards, Path(self.root))
        self.assertEqual(card.proxy_status, "complete",
                         "display-stem proxy not accepted for loose RED")


# ===========================================================================
# (5) #47 — scan onerror: an unreadable subtree is surfaced, not dropped
# ===========================================================================

class ScanOnErrorTests(unittest.TestCase):
    """An unreadable subdir (permission denied) must NOT abort the scan or
    vanish silently: scan returns the readable card(s) AND records a warning
    naming the unreadable path, surfaced via get_scan_warnings() and preflight."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_onerror_")
        # A readable, classifiable card.
        fx.make_canon_crm_card(self.root, reel="A001", model="C400",
                               folder_name="CanonA001")
        # A locked card whose media lives one level down, so os.walk must list
        # the locked dir (and fail) to reach it.
        self.bad = os.path.join(self.root, "locked_card")
        sub = os.path.join(self.bad, "M4ROOT", "CLIP")
        os.makedirs(sub)
        fx._write_bytes(os.path.join(sub, "X001C001_260203PU.MP4"),
                        b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
        # Make the locked dir unlistable.
        self._chmod_ok = False
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("running as root — chmod 0o000 does not block access")
        os.chmod(self.bad, 0o000)
        # Verify the chmod actually blocks listing on this filesystem.
        try:
            os.listdir(self.bad)
        except PermissionError:
            self._chmod_ok = True
        except OSError:
            self._chmod_ok = True

    def tearDown(self):
        # Restore perms so rmtree can clean up.
        try:
            os.chmod(self.bad, 0o755)
        except OSError:
            pass
        shutil.rmtree(self.root, ignore_errors=True)

    def test_scan_returns_good_card_and_records_warning(self):
        if not self._chmod_ok:
            self.skipTest("chmod-based unreadability not effective on this FS")
        cards = scan_input_folder(self.root)
        # The readable card still scans.
        ids = [c.card_id for c in cards]
        self.assertIn("A001", ids,
                      "scan dropped the readable card when a sibling was "
                      "unreadable")

        warnings = get_scan_warnings()
        self.assertTrue(warnings, "no scan warning recorded for an unreadable "
                                  "subtree (#47 — media could be silently lost)")
        self.assertTrue(
            any("locked_card" in w for w in warnings),
            f"scan warning does not name the unreadable path: {warnings}")

    def test_unreadable_subtree_surfaced_in_preflight(self):
        if not self._chmod_ok:
            self.skipTest("chmod-based unreadability not effective on this FS")
        cards = scan_input_folder(self.root)
        out = os.path.join(self.root, "out")
        os.makedirs(out)
        pf = run_preflight_checks(cards, out, self.root, 8000)
        self.assertTrue(
            any("locked_card" in w for w in pf.warnings),
            f"preflight did not surface the unreadable-subtree warning: "
            f"{pf.warnings}")

    def test_warning_mechanism_independent_of_chmod(self):
        # Robust fallback that does not depend on filesystem permissions:
        # drive the onerror path directly by monkeypatching os.walk to raise the
        # error callback, proving the warning collection + reset works.
        import builtins  # noqa: F401  (keep namespace explicit)
        orig_walk = os.walk

        def fake_walk(top, *a, **kw):
            onerror = kw.get("onerror")
            if onerror is not None:
                err = OSError(13, "Permission denied",
                              os.path.join(self.root, "synthetic_locked"))
                err.filename = os.path.join(self.root, "synthetic_locked")
                onerror(err)
            # Delegate to the real walk so the good card still scans.
            yield from orig_walk(top, *a, **{k: v for k, v in kw.items()
                                             if k != "onerror"})

        os.walk = fake_walk
        try:
            cards = scan_input_folder(self.root)
        finally:
            os.walk = orig_walk

        self.assertIn("A001", [c.card_id for c in cards])
        warnings = get_scan_warnings()
        self.assertTrue(
            any("synthetic_locked" in w for w in warnings),
            f"onerror callback did not record a warning: {warnings}")


# ===========================================================================
# (HOLE 1, CRITICAL) custom_root disambiguation: two distinct cards under one
#   camera-type folder must get DISTINCT proxy dirs in custom_root mode too.
# ===========================================================================

class CustomRootProxyScopingTests(unittest.TestCase):
    """The Phase-4 fix keys the disambiguation collision on the card's REAL base
    `_Proxy` folder under the CHOSEN mode. In custom_root, that base is
    `{output_base}/{cam_leaf}_Proxy` (keyed on the camera-folder leaf only), so
    distinct cards from DIFFERENT camera-type folders that merely share a leaf
    ("FX6") all collide on one custom-root `_Proxy` and MUST be disambiguated.

    This is the precise HOLE 1 scenario: the two cards live under DIFFERENT
    camera-type folders (day1/Videos/FX6 and day2/Videos/FX6), so in SIBLING
    mode their bases differ (no collision, no subfolder needed); only in
    custom_root do they collide. Sibling-only collision keying missed this and
    let two cards write into one custom-root folder."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_customroot_")
        # Two SEPARATE camera-type folders that share the leaf name "FX6".
        self.v1 = os.path.join(self.root, "day1", "Videos", "FX6")
        self.v2 = os.path.join(self.root, "day2", "Videos", "FX6")
        os.makedirs(self.v1)
        os.makedirs(self.v2)
        self.custom = tempfile.mkdtemp(prefix="ptx_customout_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.custom, ignore_errors=True)

    def _two_cards(self):
        # SAME reel on both offloads → identical clip filenames, so the two
        # cards genuinely collide when they land in one custom_root _Proxy
        # folder (disjoint-stem cards may now legitimately share a folder).
        fx.make_sony_offload(self.v1, reel="A001", model="ILME-FX6",
                             folder_name="A001_d1")
        fx.make_sony_offload(self.v2, reel="A001", model="ILME-FX6",
                             folder_name="A001_d2")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 2,
                         "expected two distinct Sony offloads (separate FX6 "
                         "camera folders)")
        # Precondition for HOLE 1: distinct camera-type folders (so sibling
        # bases differ) but the SAME leaf name.
        ctfs = [_real(engine._find_camera_type_folder(c)) for c in cards]
        self.assertNotEqual(ctfs[0], ctfs[1])
        self.assertEqual(Path(ctfs[0]).name, Path(ctfs[1]).name)
        return cards

    def test_custom_root_offloads_get_distinct_proxy_dirs(self):
        cards = self._two_cards()
        # Assign for the ACTUAL custom_root mode/base, then derive in that mode.
        engine._assign_proxy_dirs(cards, output_mode="custom_root",
                                  output_base=self.custom)
        a, b = cards
        da = derive_proxy_dir(a, "custom_root", self.custom)
        db = derive_proxy_dir(b, "custom_root", self.custom)

        self.assertNotEqual(
            _real(da), _real(db),
            f"two distinct offloads sharing leaf FX6 collapsed to ONE "
            f"custom_root proxy dir (HOLE 1): {da}")
        self.assertFalse(
            _nested(da, db),
            f"one offload's custom_root proxy dir nests inside the other's: "
            f"{da} vs {db}")
        # Both live under the custom output base, not the source tree.
        self.assertTrue(_real(da).startswith(_real(self.custom)))
        self.assertTrue(_real(db).startswith(_real(self.custom)))
        # The disambiguation subfolder is what makes them distinct.
        self.assertNotEqual((a.proxy_subfolder, _real(da)),
                            (b.proxy_subfolder, _real(db)),
                            "custom_root offloads share subfolder/dir")

    def test_sibling_distinct_without_needing_disambiguation(self):
        # custom_root-specific case kept alongside the sibling case: in sibling
        # mode the two FX6 folders have DISTINCT bases already (distinct
        # parents), so dirs are distinct even with no subfolder — confirming the
        # mode argument is honored and the collision logic doesn't over-fire.
        cards = self._two_cards()
        engine._assign_proxy_dirs(cards, output_mode="sibling", output_base="")
        a, b = cards
        da = derive_proxy_dir(a, "sibling", "")
        db = derive_proxy_dir(b, "sibling", "")
        self.assertNotEqual(_real(da), _real(db),
                            "sibling-mode FX6 offloads collapsed to one dir")
        self.assertFalse(_nested(da, db))


# ===========================================================================
# (HOLE 2) case-insensitive filesystems: card-folder leaves differing ONLY by
#   case must still get distinct proxy dirs (always-appended numeric ordinal).
# ===========================================================================

class CaseInsensitiveProxyScopingTests(unittest.TestCase):
    """On a case-insensitive FS (APFS/exFAT/SMB) two leaves that differ only by
    case (`Day1` vs `DAY1`) are the SAME directory on disk. The fix always
    appends a numeric ordinal to the subfolder so the two cards still resolve to
    DISTINCT proxy dirs even under casefold comparison. We construct the two
    cards directly (the FS would merge two case-only folders on disk, hiding the
    in-memory dedup we want to exercise)."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_caseins_")
        self.videos = os.path.join(self.root, "Videos", "FX6")
        os.makedirs(self.videos)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _card(self, leaf, card_id):
        cf = os.path.join(self.videos, leaf)
        clip = MediaClip(
            path=os.path.join(cf, "x.mp4"), filename="x.mp4", extension=".mp4",
            card_id=card_id, camera_type="Sony", card_folder=cf)
        return CardInfo(card_id=card_id, camera_type="Sony", camera_label="FX6",
                        card_folder=cf, clips=[clip])

    def test_case_only_leaves_get_casefold_distinct_dirs(self):
        a = self._card("Day1", "A001")
        b = self._card("DAY1", "B001")
        # Sanity: the camera-type folder resolves to the shared Videos/FX6 for
        # both, so they DO collide on the base _Proxy dir (the precondition the
        # fix must disambiguate).
        self.assertEqual(_real(engine._find_camera_type_folder(a)),
                         _real(engine._find_camera_type_folder(b)))

        engine._assign_proxy_dirs([a, b], "sibling", "")
        da = derive_proxy_dir(a)
        db = derive_proxy_dir(b)

        # The KEY assertion (HOLE 2): distinct even under casefold — a
        # case-insensitive FS would treat .lower()-equal paths as one directory.
        self.assertNotEqual(
            da.casefold(), db.casefold(),
            f"case-only-differing card leaves resolved to the SAME proxy dir "
            f"on a case-insensitive FS: {da} vs {db}")
        self.assertNotEqual(
            (a.proxy_subfolder or "").casefold(),
            (b.proxy_subfolder or "").casefold(),
            f"proxy_subfolders collide under casefold: "
            f"{a.proxy_subfolder!r} vs {b.proxy_subfolder!r}")
        self.assertFalse(_nested(da, db))

    def test_finalize_specs_case_only_distinct(self):
        # The render-side twin (_finalize_spec_proxy_dirs) must apply the same
        # casefold-safe disambiguation so render writes to distinct dirs too.
        a = self._card("Day1", "A001")
        b = self._card("DAY1", "B001")
        specs = build_timeline_specs([a, b], "sibling", "")
        engine._finalize_spec_proxy_dirs(specs, "sibling", "")
        # Map each spec back to its card_folder leaf.
        dirs = {Path(s.card_folder).name: s.proxy_dir for s in specs}
        self.assertEqual(len(dirs), 2, "expected one spec per case-only card")
        d1, d2 = dirs["Day1"], dirs["DAY1"]
        self.assertNotEqual(
            d1.casefold(), d2.casefold(),
            f"render-side proxy dirs collide under casefold: {d1} vs {d2}")


# ===========================================================================
# (HOLE 4) detect == render parity in custom_root: the folder detection sets on
#   the card must equal the folder render writes to.
# ===========================================================================

class DetectRenderParityTests(unittest.TestCase):
    """`_detect_existing_proxies` (which sets `card.proxy_folder` used by cleanup)
    and render (`_finalize_spec_proxy_dirs` → `spec.proxy_dir`) must resolve to
    the SAME directory for the SAME card in the SAME mode — otherwise cleanup and
    render disagree and proxies are missed or orphaned (HOLE 4 / #49)."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_parity_")
        self.videos = os.path.join(self.root, "Videos", "FX6")
        os.makedirs(self.videos)
        self.custom = tempfile.mkdtemp(prefix="ptx_parityout_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.custom, ignore_errors=True)

    def test_detect_folder_matches_render_dir_custom_root(self):
        fx.make_sony_offload(self.videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_only")
        cards = scan_input_folder(self.root)
        card = cards[0]

        # Render side: build specs and finalize for custom_root.
        specs = build_timeline_specs(cards, "custom_root", self.custom)
        engine._finalize_spec_proxy_dirs(specs, "custom_root", self.custom)
        render_dir = next(s.proxy_dir for s in specs
                          if s.card_id == card.card_id)

        # Detection side: place a proxy in the derived custom_root dir, then
        # detect for the SAME mode/base so card.proxy_folder is populated.
        derived = derive_proxy_dir(card, "custom_root", self.custom)
        fx.write_proxy_file(derived, Path(card.clips[0].filename).stem)
        engine._detect_existing_proxies(cards, Path(self.root),
                                        "custom_root", self.custom)

        self.assertIsNotNone(card.proxy_folder,
                             "detection did not set proxy_folder")
        self.assertEqual(
            _real(card.proxy_folder), _real(render_dir),
            f"detect/cleanup dir != render dir in custom_root:\n"
            f"  detect={card.proxy_folder}\n  render={render_dir}")
        # And both equal derive_proxy_dir (the single source of truth).
        self.assertEqual(_real(card.proxy_folder), _real(derived))

    def test_detect_folder_matches_render_dir_with_collision(self):
        # Two distinct offloads from DIFFERENT camera folders sharing leaf FX6
        # (the HOLE 1 custom_root collision), with the SAME reel so their clip
        # filenames genuinely collide: each card's detect folder must match ITS
        # OWN render dir, never the sibling's.
        v1 = os.path.join(self.root, "day1", "Videos", "FX6")
        v2 = os.path.join(self.root, "day2", "Videos", "FX6")
        os.makedirs(v1)
        os.makedirs(v2)
        fx.make_sony_offload(v1, reel="A001", model="ILME-FX6",
                             folder_name="A001_d1")
        fx.make_sony_offload(v2, reel="A001", model="ILME-FX6",
                             folder_name="A001_d2")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 2)
        specs = build_timeline_specs(cards, "custom_root", self.custom)
        engine._finalize_spec_proxy_dirs(specs, "custom_root", self.custom)

        for card in cards:
            derived = derive_proxy_dir(card, "custom_root", self.custom)
            fx.write_proxy_file(derived, Path(card.clips[0].filename).stem)
        engine._detect_existing_proxies(cards, Path(self.root),
                                        "custom_root", self.custom)

        # Detect dirs must be distinct (no collapse) AND each match its own
        # render dir.
        for c in cards:
            self.assertIsNotNone(
                c.proxy_folder,
                f"detection (custom_root) did not set proxy_folder for "
                f"{c.card_id} — it targeted a different mode/dir than render")
        detect_dirs = {_real(c.proxy_folder) for c in cards}
        self.assertEqual(len(detect_dirs), 2,
                         "collision cards collapsed to one detect folder")
        for card in cards:
            render_dir = next(
                s.proxy_dir for s in specs
                if s.card_folder == card.card_folder)
            self.assertEqual(
                _real(card.proxy_folder), _real(render_dir),
                f"collision card {card.card_id}: detect dir != its render dir")


# ===========================================================================
# (HOLE 5) mtime provenance: a proxy OLDER than its source clip cannot mark a
#   card complete (a real proxy is rendered AFTER the source exists).
# ===========================================================================

class ProxyMtimeProvenanceTests(unittest.TestCase):
    """A stale / aborted / hand-placed same-name proxy whose mtime predates the
    source clip by MORE than the camera-clock skew tolerance
    (_PROXY_MTIME_SKEW_TOLERANCE_SEC) must NOT count toward 'complete' — the
    card stays 'partial' and is re-rendered. A proxy at least as new as the
    source (or within the skew bound — see ClockSkewStalenessTests) IS
    accepted."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_mtime_")
        self.videos = os.path.join(self.root, "Videos", "C400")
        os.makedirs(self.videos)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _card(self):
        fx.make_canon_crm_card(self.videos, reel="A001", model="C400",
                               folder_name="CanonA001")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 1)
        return cards, cards[0]

    def test_stale_proxy_is_not_complete(self):
        cards, card = self._card()
        src = card.clips[0].path
        stem = Path(card.clips[0].filename).stem
        pdir = derive_proxy_dir(card)

        now = time.time()
        os.utime(src, (now, now))
        proxy = fx.write_proxy_file(pdir, stem, size_bytes=9 * 1024)
        # Proxy predates the source by clearly MORE than the camera-clock skew
        # tolerance — unambiguously stale, not clock skew.
        stale = now - engine._PROXY_MTIME_SKEW_TOLERANCE_SEC - 24 * 3600
        os.utime(proxy, (stale, stale))

        engine._detect_existing_proxies(cards, Path(self.root))
        self.assertNotEqual(
            card.proxy_status, "complete",
            "a proxy OLDER than its source wrongly marked the card complete — "
            "stale/aborted output would skip re-render (HOLE 5)")
        self.assertEqual(card.proxy_status, "partial")

    def test_fresh_proxy_is_complete(self):
        # Positive control: a usable proxy at least as new as the source IS
        # accepted as complete.
        cards, card = self._card()
        src = card.clips[0].path
        stem = Path(card.clips[0].filename).stem
        pdir = derive_proxy_dir(card)

        now = time.time()
        os.utime(src, (now, now))
        proxy = fx.write_proxy_file(pdir, stem, size_bytes=9 * 1024)
        os.utime(proxy, (now + 3600, now + 3600))  # proxy NEWER than source

        engine._detect_existing_proxies(cards, Path(self.root))
        self.assertEqual(
            card.proxy_status, "complete",
            "a usable, fresh proxy was not detected as complete (HOLE 5 "
            "over-correction would needlessly re-render)")
        self.assertTrue(card.already_proxied)

    def test_equal_mtime_proxy_is_complete(self):
        # Boundary: proxy mtime == source mtime is acceptable (>=), not stale.
        cards, card = self._card()
        src = card.clips[0].path
        stem = Path(card.clips[0].filename).stem
        pdir = derive_proxy_dir(card)

        now = time.time()
        os.utime(src, (now, now))
        proxy = fx.write_proxy_file(pdir, stem, size_bytes=9 * 1024)
        os.utime(proxy, (now, now))  # exactly equal

        engine._detect_existing_proxies(cards, Path(self.root))
        self.assertEqual(card.proxy_status, "complete",
                         "proxy mtime == source mtime should satisfy the >= "
                         "provenance check")


# ===========================================================================
# (HOLE 3) UseUniqueFilenames must stay False (render-only Resolve setting).
#   Lightweight source-level guard so a flip back to True is caught.
# ===========================================================================

class UseUniqueFilenamesGuardTests(unittest.TestCase):
    """`UseUniqueFilenames:True` would make Resolve append a suffix to output
    stems, breaking exact-stem post-render verification. Per-card proxy dirs
    (not unique filenames) are what prevent cross-card overwrite, so the render
    settings MUST keep `UseUniqueFilenames` False. We assert against the source
    of `render_proxies` so a regression to True (or removing the False setting)
    is caught without a live Resolve."""

    def test_render_sets_use_unique_filenames_false(self):
        # The render settings are applied by output_profiles.apply_to_project
        # (whatever the profile); render_proxies must route through it.
        import output_profiles
        # render_proxies wraps _render_proxies (LUT staging cleanup).
        self.assertIn("_render_proxies(", inspect.getsource(engine.render_proxies))
        self.assertIn("_apply_output_profile(",
                      inspect.getsource(engine._render_proxies))
        src = inspect.getsource(output_profiles.apply_to_project)
        # The active render setting (key: value), tolerant of quote style/space.
        setting = re.search(
            r'["\']UseUniqueFilenames["\']\s*:\s*(True|False)', src)
        self.assertIsNotNone(
            setting,
            "render_proxies no longer sets UseUniqueFilenames at all — the "
            "render settings must explicitly keep it False (HOLE 3)")
        self.assertEqual(
            setting.group(1), "False",
            "render_proxies sets UseUniqueFilenames to True — Resolve would "
            "suffix output stems and break exact-stem verification (HOLE 3)")
        # Defensive: there must be NO ':True' variant of this setting anywhere
        # in the function (e.g. a stray second SetRenderSettings call).
        self.assertIsNone(
            re.search(r'["\']UseUniqueFilenames["\']\s*:\s*True', src),
            "found a UseUniqueFilenames:True render setting (HOLE 3)")


class R5Mk2HybridCardScanTests(unittest.TestCase):
    """R5 Mark II hybrid card: XF-AVC video reels under XFVC/, stills under
    DCIM/. The scan must surface the video as one card and must NEVER pull
    the mixed-in photos into the transcode clip list."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_xfvc_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_xfvc_card_scans_video_only(self):
        fx.make_canon_xfvc_card(self.root, with_photos=True, n_clips=3)
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card.camera_label, "R5Mk2")
        self.assertEqual(card.card_id, "A0001")
        self.assertEqual(len(card.clips), 3)
        exts = {c.extension.lower() for c in card.clips}
        self.assertEqual(exts, {".mp4"},
                         "photos (CR3/JPG) must never appear as clips")
        # Model label is real (not a bare ecosystem token) → no review gate.
        self.assertFalse(getattr(card, "needs_review", False))

    def test_xfvc_card_folder_is_card_root_not_reel(self):
        card_root = fx.make_canon_xfvc_card(self.root, with_photos=True)
        cards = scan_input_folder(self.root)
        self.assertEqual(os.path.normpath(cards[0].card_folder),
                         os.path.normpath(card_root))


if __name__ == "__main__":
    unittest.main()
