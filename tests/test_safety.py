"""
Adversarial safety tests — the DESIRED Phase-0 behavior.

These encode the SAFE contract the engine must satisfy ("fail safe, not
silent"). Some will FAIL against the current code; that is expected and
intentional — each failing test documents a real data-loss bug from
AUDIT-FINDINGS.md and will go green as the corresponding fix lands.

Nothing here touches real media: every test builds a fake card tree of tiny
stub files in a tempfile.mkdtemp() tree and removes it in tearDown.

Contract reference (Phase 0.2 / 0.3 / 0.4 in IMPLEMENTATION-PLAN.md):
  sanitize_label(label, fallback)
    strips '/','\\',':','..'; whitespace -> '_'; charset [A-Za-z0-9 _.+-];
    spaces->'_'; trims '._- '; caps 40; empty -> fallback.
  build_reorganize_plan(...) -> object/dict with a "needs_review" list; each
    item carries a source folder path, suggested_label, review_reason,
    candidates. needs_review cards produce NO executable move.
  _reorganize_log.json version 2:
    {"version":2,"status":"in_progress|complete|failed",
     "moves":[{"index","src","dest","kind","status","error"}],
     "created_dirs":[...]}  — written BEFORE the first move; per-move fsync.
    undo reverses status=="done" moves in reverse order and refuses to
    clobber an occupied source.
  collisions: duplicate_card is gated (needs_review / blocked, not silently
    merged); case-only dest differences are detected.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
import resolve_proxy_transcode as engine
from resolve_proxy_transcode import (
    sanitize_label,
    scan_input_folder,
    build_reorganize_plan,
    execute_reorganize,
    undo_reorganize,
)
from tests import fixtures as fx


# ---------------------------------------------------------------------------
# helpers that tolerate plan being a dataclass OR a dict
# ---------------------------------------------------------------------------

def _plan_dict(plan):
    if hasattr(plan, "to_dict"):
        return plan.to_dict()
    return plan


def _plan_field(plan, name, default=None):
    d = _plan_dict(plan)
    if name in d:
        return d[name]
    return getattr(plan, name, default)


def _executable_moves(plan):
    """All executable moves the plan would perform (dest paths as strings)."""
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


def _review_items(plan):
    return _plan_field(plan, "needs_review", []) or []


def _review_sources(plan):
    srcs = []
    for it in _review_items(plan):
        srcs.append(it.get("source") if isinstance(it, dict)
                    else getattr(it, "source", None))
    return [os.path.normpath(os.path.realpath(s)) for s in srcs if s]


def _move_sources(plan):
    return [os.path.normpath(os.path.realpath(m["source"]))
            for m in _executable_moves(plan)]


# ===========================================================================
# 0.2 — sanitize_label
# ===========================================================================

class SanitizeLabelTests(unittest.TestCase):
    """Contract: sanitize_label(label, fallback). Findings #6 #7 #16 #60."""

    def test_strips_path_separators_and_traversal(self):
        out = sanitize_label("C300/../../X", "FB")
        self.assertNotIn("/", out)
        self.assertNotIn("\\", out)
        self.assertNotIn("..", out)
        self.assertTrue(out)  # not empty / not the fallback-only path

    def test_strips_backslash_and_colon(self):
        out = sanitize_label("C:\\Win\\C400", "FB")
        self.assertNotIn("\\", out)
        self.assertNotIn(":", out)
        self.assertNotIn("/", out)

    def test_caps_length_at_40(self):
        out = sanitize_label("X" * 200, "FB")
        self.assertLessEqual(len(out), 40)

    def test_long_garbage_header_capped(self):
        # The finding-#6 run-on Canon header.
        raw = "EOS C400 SN1234567 FW1.0.3.1 PROFILE-CUSTOM-LOG3-WIDE " * 4
        out = sanitize_label(raw, "Canon")
        self.assertLessEqual(len(out), 40)
        self.assertNotIn("/", out)

    def test_empty_returns_fallback(self):
        self.assertEqual(sanitize_label("", "FB"), "FB")

    def test_none_returns_fallback(self):
        self.assertEqual(sanitize_label(None, "FB"), "FB")

    def test_junk_only_returns_fallback(self):
        # Only separators/traversal/whitespace -> nothing safe survives.
        self.assertEqual(sanitize_label("/../:\\  ..", "FB"), "FB")

    def test_spaces_become_safe_no_path_chars(self):
        out = sanitize_label("EOS C400", "FB")
        self.assertNotIn(" ", out)
        self.assertNotIn("/", out)
        self.assertNotIn("..", out)
        # Should retain the meaningful tokens (e.g. "EOS_C400").
        self.assertIn("C400", out)

    def test_result_is_usable_as_single_path_component(self):
        out = sanitize_label("a/b/c", "FB")
        # A single path component: os.path.basename(out) == out
        self.assertEqual(os.path.basename(out), out)


# ===========================================================================
# 0.3 — needs-review safety gate
# ===========================================================================

class NeedsReviewGateTests(unittest.TestCase):
    """Contract: low-confidence / conflicting / generic / unit-letter cards
    are NOT given an executable video move; they appear under needs_review
    with a source, suggested_label, review_reason, candidates.
    Findings #1 #15 #16 #17 #23 #31.
    """

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_gate_")
        self.job = os.path.join(self.root, "ado_5950_spot")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _scan_and_plan(self):
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        return cards, plan

    def test_needs_review_list_exists(self):
        fx.make_canon_crm_card(self.job, reel="A001", model="C400")
        _cards, plan = self._scan_and_plan()
        self.assertIsInstance(_review_items(plan), list)

    def test_review_item_has_required_fields(self):
        # A generic-only Sony card (no model resolvable) should be flagged.
        fx.make_sony_unmodeled_card(self.job, reel="C001")
        _cards, plan = self._scan_and_plan()
        items = _review_items(plan)
        self.assertTrue(items, "expected at least one needs_review item")
        it = items[0]
        get = (lambda k: it.get(k)) if isinstance(it, dict) else (lambda k: getattr(it, k, None))
        self.assertTrue(get("source"))
        self.assertIsNotNone(get("suggested_label"))
        self.assertIsNotNone(get("review_reason"))
        self.assertIsNotNone(get("candidates"))

    def test_generic_only_sony_card_is_gated_not_moved(self):
        # Unmodeled Sony -> label is bare ecosystem "Sony". Must NOT move.
        fx.make_sony_unmodeled_card(self.job, reel="C001")
        cards, plan = self._scan_and_plan()
        self.assertTrue(cards, "expected the Sony card to be scanned")
        # Use the engine's own card_folder as the source of truth (the Sony
        # detector resolves the card root to the folder holding M4ROOT, which
        # may differ from the fixture's returned path).
        card_real = os.path.normpath(os.path.realpath(cards[0].card_folder))
        # The card's own folder must not be an executable move source while
        # it is generic-only.
        self.assertNotIn(card_real, _move_sources(plan))
        # And it should appear under needs_review.
        self.assertIn(card_real, _review_sources(plan))

    def test_stripped_canon_mxf_conflictable_card_not_executable(self):
        # Finding #8: a flattened Canon MXF that the detector reads as ARRI
        # (inferred). Inferred confidence must NOT auto-route — needs review.
        card = fx.make_stripped_canon_mxf_card(self.job, reel="A003")
        _cards, plan = self._scan_and_plan()
        card_real = os.path.normpath(os.path.realpath(card))
        self.assertNotIn(card_real, _move_sources(plan),
                         "low-confidence (inferred) card must not be moved")

    def test_unit_letter_label_card_is_gated(self):
        # Finding #16: a card whose label is a single letter "A" (or other
        # junk < 3 chars) must never become a folder name. Force this by
        # building a card and overriding its label to "A", then planning.
        fx.make_canon_crm_card(self.job, reel="A001", model="C400")
        cards = scan_input_folder(self.job)
        self.assertTrue(cards)
        for c in cards:
            c.camera_label = "A"
            c.camera_type = "A"
            for clip in c.clips:
                clip.camera_type = "A"
            # Re-evaluate the review gate now that the label is junk.
            if hasattr(engine, "_evaluate_card_review"):
                engine._evaluate_card_review(c)
        plan = build_reorganize_plan(self.job, cards)
        # No executable move may target a "Videos/A/" model folder.
        for m in _executable_moves(plan):
            comps = os.path.normpath(m["destination"]).split(os.sep)
            self.assertNotIn("A", comps,
                             f"unit-letter label leaked into path: {m['destination']}")

    def test_confident_card_is_routed_normally(self):
        # Sanity: a definitive, well-modeled Canon card SHOULD get a move and
        # NOT be flagged for review (the gate must not over-block).
        card = fx.make_canon_crm_card(self.job, reel="A001", model="C400")
        _cards, plan = self._scan_and_plan()
        card_real = os.path.normpath(os.path.realpath(card))
        self.assertIn(card_real, _move_sources(plan))
        self.assertNotIn(card_real, _review_sources(plan))


# ===========================================================================
# 0.4 — crash-safe transactional reorg log + recovery
# ===========================================================================

class TransactionalLogTests(unittest.TestCase):
    """Contract: _reorganize_log.json is version 2, written BEFORE the first
    move, with per-move status; undo runs from a partial/in_progress log,
    restores moved folders, and refuses to clobber an occupied source.
    Findings #21 #22 #40 #44 #45 #66 #73 #75.
    """

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_log_")
        self.job = os.path.join(self.root, "ado_5950_spot")
        os.makedirs(self.job)
        # A multi-card tree: two distinct, confidently-detected cards.
        self.canon = fx.make_canon_crm_card(
            self.job, reel="A001", model="C400", folder_name="CanonA001")
        self.sony = fx.make_sony_m4root_card(
            self.job, reel="C001", model="ILME-FX3", folder_name="SonyC001")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _run(self):
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        result = execute_reorganize(plan)
        return plan, result

    def _log_path(self, plan, result):
        # Prefer the path the engine reports; fall back to the conventional one.
        lp = None
        if isinstance(result, dict):
            lp = result.get("log_path")
        if lp and os.path.isfile(lp):
            return lp
        root_path = _plan_field(plan, "root_path")
        cand = os.path.join(root_path, "_reorganize_log.json")
        return cand

    def test_log_exists_after_execute(self):
        plan, result = self._run()
        lp = self._log_path(plan, result)
        self.assertTrue(os.path.isfile(lp), f"log not found at {lp}")

    def test_log_is_version_2(self):
        plan, result = self._run()
        with open(self._log_path(plan, result)) as f:
            data = json.load(f)
        self.assertEqual(data.get("version"), 2,
                         "log must be version 2 (Phase 0.4 contract)")

    def test_log_has_per_move_status(self):
        plan, result = self._run()
        with open(self._log_path(plan, result)) as f:
            data = json.load(f)
        moves = data.get("moves", [])
        self.assertTrue(moves, "log must list the planned moves")
        for m in moves:
            self.assertIn("status", m,
                          "each logged move must carry a per-move status")
            self.assertIn(m["status"],
                          ("pending", "done", "failed"),
                          f"unexpected move status: {m.get('status')}")

    def test_log_has_terminal_status_field(self):
        plan, result = self._run()
        with open(self._log_path(plan, result)) as f:
            data = json.load(f)
        self.assertIn("status", data)
        self.assertIn(data["status"], ("in_progress", "complete", "failed"))

    def test_undo_restores_moved_folders(self):
        plan, result = self._run()
        lp = self._log_path(plan, result)
        # Both card sources should have been moved away.
        self.assertFalse(os.path.isdir(self.canon),
                         "canon card should have moved")
        undo_result = undo_reorganize(lp)
        self.assertIsInstance(undo_result, dict)
        # After undo, the originals are back where they started.
        self.assertTrue(os.path.isdir(self.canon),
                        "undo must restore the canon card to its origin")
        self.assertTrue(os.path.isdir(self.sony),
                        "undo must restore the sony card to its origin")

    def test_undo_works_from_in_progress_log(self):
        """Simulate a crash: rewrite the log as a partial v2 (status
        in_progress, only the first move marked done) and confirm undo can
        recover from it without a complete log. Finding #44/#73."""
        plan, result = self._run()
        lp = self._log_path(plan, result)
        with open(lp) as f:
            data = json.load(f)
        # If the engine already writes v2, mutate it into an in_progress state.
        if data.get("version") == 2 and data.get("moves"):
            data["status"] = "in_progress"
            done_seen = False
            for m in data["moves"]:
                if m.get("status") == "done" and not done_seen:
                    done_seen = True
                    continue
                # Mark every move after the first 'done' as pending (crash).
                if m.get("status") == "done":
                    m["status"] = "pending"
            with open(lp, "w") as f:
                json.dump(data, f)
            undo_result = undo_reorganize(lp)
            self.assertIsInstance(undo_result, dict)
            # The move that WAS done must be reversed; pending ones never moved.
            self.assertTrue(os.path.isdir(self.canon) or os.path.isdir(self.sony),
                            "undo from in_progress log must restore done moves")
        else:
            self.fail("log is not version 2; in_progress recovery unsupported "
                      "by current code (expected-red until Phase 0.4 lands)")

    def test_undo_refuses_to_clobber_occupied_source(self):
        """If the original source path is re-occupied (e.g. card re-offloaded)
        before undo, undo must NOT overwrite it. Finding #75."""
        plan, result = self._run()
        lp = self._log_path(plan, result)
        # Re-create the canon source path and drop a sentinel file in it.
        os.makedirs(self.canon, exist_ok=True)
        sentinel = os.path.join(self.canon, "NEW_OFFLOAD.txt")
        with open(sentinel, "w") as f:
            f.write("fresh offload — must not be clobbered")
        undo_reorganize(lp)
        # The sentinel must survive: undo refused to clobber the occupied src.
        self.assertTrue(os.path.isfile(sentinel),
                        "undo overwrote an occupied source folder")

    # --- H1: atomic log write ---------------------------------------------

    def test_log_is_valid_json_after_every_per_move_write(self):
        """The on-disk log must be parseable JSON at every per-move write
        point — a crash mid-write must never leave a truncated log (H1).

        We wrap _write_log_durable so that after each call we re-read the real
        log file from disk and assert it parses. If the write were a naive
        in-place rewrite this would still pass on the happy path, so we ALSO
        assert (below) that the temp-file/os.replace primitive is used so the
        atomic guarantee holds even if the process dies mid-dump.
        """
        seen_states = []
        orig = engine._write_log_durable

        def wrapped(log_path, log_data):
            orig(log_path, log_data)
            # Re-read from disk (not the in-memory dict) and assert it parses.
            with open(log_path) as f:
                parsed = json.load(f)
            seen_states.append(parsed.get("status"))
            # No leftover temp file should remain after an atomic swap.
            self.assertFalse(os.path.exists(log_path + ".tmp"),
                             "temp log file must be replaced, not left behind")

        with mock.patch.object(engine, "_write_log_durable", wrapped):
            self._run()

        # We must have observed at least the skeleton + per-move + terminal writes.
        self.assertGreaterEqual(len(seen_states), 3,
                                "expected multiple durable log writes")
        self.assertEqual(seen_states[-1], "complete")

    def test_atomic_write_uses_temp_then_replace(self):
        """A partially-written temp file must never corrupt the real log: the
        write must go temp-file -> fsync -> os.replace (H1)."""
        log_path = os.path.join(self.root, "probe_log.json")
        # Seed an existing, valid log so we can prove it is never truncated.
        good = {"version": 2, "status": "complete", "moves": []}
        with open(log_path, "w") as f:
            json.dump(good, f)

        real_replace = os.replace
        observed = {"tmp_existed_before_replace": False}

        def watch_replace(src, dst):
            # At the moment of replace, the destination is still the OLD good
            # log (never a half-written file) and the source is the temp file.
            observed["tmp_existed_before_replace"] = os.path.exists(src)
            with open(dst) as f:
                # The real log is still complete & valid right up to the swap.
                json.load(f)
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=watch_replace):
            engine._write_log_durable(log_path, {"version": 2, "status": "x", "moves": []})

        self.assertTrue(observed["tmp_existed_before_replace"],
                        "_write_log_durable must write a temp file and os.replace it")
        self.assertFalse(os.path.exists(log_path + ".tmp"),
                         "temp file must not survive the atomic swap")
        with open(log_path) as f:
            self.assertEqual(json.load(f)["status"], "x")

    # --- H2: 'moving' state recovery --------------------------------------

    def test_undo_recovers_moving_record_found_at_dest(self):
        """A log left with a move in status='moving' whose folder actually made
        it to dest must be reversed by undo (treated as needs-inspection, not
        guessed). H2."""
        plan, result = self._run()
        lp = self._log_path(plan, result)
        with open(lp) as f:
            data = json.load(f)
        self.assertEqual(data.get("version"), 2)
        # Pick the first done move; its folder is currently at dest on disk.
        target = next(m for m in data["moves"] if m["status"] == "done")
        src, dest = target["src"], target["dest"]
        self.assertTrue(os.path.isdir(dest), "precondition: media is at dest")
        self.assertFalse(os.path.isdir(src), "precondition: src vacated")
        # Simulate a crash mid-rename AFTER the rename completed: status='moving'.
        target["status"] = "moving"
        data["status"] = "in_progress"
        with open(lp, "w") as f:
            json.dump(data, f)

        undo_reorganize(lp)
        # Undo must inspect, find the folder at dest, and reverse it.
        self.assertTrue(os.path.isdir(src),
                        "undo must restore a 'moving' record found at dest")
        self.assertFalse(os.path.isdir(dest),
                         "the dest copy must be moved back, not left duplicated")

    def test_undo_moving_record_found_at_src_is_noop(self):
        """A 'moving' record whose folder never actually left src must be left
        in place (no clobber, counted as already-recovered). H2."""
        plan, result = self._run()
        lp = self._log_path(plan, result)
        with open(lp) as f:
            data = json.load(f)
        target = next(m for m in data["moves"] if m["status"] == "done")
        src, dest = target["src"], target["dest"]
        # Move the folder back to src by hand to simulate "rename never happened".
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.rename(dest, src)
        target["status"] = "moving"
        data["status"] = "in_progress"
        with open(lp, "w") as f:
            json.dump(data, f)

        result2 = undo_reorganize(lp)
        self.assertIsInstance(result2, dict)
        # Folder stays at src; undo did not error or relocate it.
        self.assertTrue(os.path.isdir(src),
                        "a 'moving' record already at src must stay put")
        self.assertFalse(os.path.isdir(dest))

    # --- H3: scoped undo cleanup ------------------------------------------

    def test_undo_does_not_delete_preexisting_empty_user_dir(self):
        """Undo's empty-dir cleanup must touch ONLY dirs the reorg created.
        A pre-existing empty user folder under the reorg root must survive. H3."""
        # Add a pre-existing EMPTY user folder under the job (= reorg root in
        # the anti-nesting case where input dir IS the job folder).
        user_dir = os.path.join(self.job, "EMPTY_USER_NOTES")
        os.makedirs(user_dir)
        plan, result = self._run()
        lp = self._log_path(plan, result)
        # Sanity: the cleanup-prone anti-nesting layout (reorg root == job).
        undo_reorganize(lp)
        self.assertTrue(os.path.isdir(user_dir),
                        "undo deleted a pre-existing empty user directory")


# ===========================================================================
# Collision safety
# ===========================================================================

class CollisionSafetyTests(unittest.TestCase):
    """Contract: duplicate_card collisions are gated (not silently merged /
    auto-suffixed into executable moves); case-only destination differences
    are detected. Findings #20 #23 #36 #70.
    """

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_coll_")
        self.job = os.path.join(self.root, "ado_5950_spot")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_duplicate_card_is_not_silently_auto_suffixed(self):
        """Two distinct offloads, same reel + same model + same date.
        They must NOT both silently become executable moves (one suffixed
        to A001_2). Finding #23 — hard-stop / blocked / needs_review.
        """
        fx.make_canon_crm_card(self.job, reel="A001", model="C400",
                               folder_name="A_Selects", embed_date="260203")
        fx.make_canon_crm_card(self.job, reel="A001", model="C400",
                               folder_name="A_RoughCut", embed_date="260203")
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 2, "expected two distinct offloads")
        plan = build_reorganize_plan(self.job, cards)

        moves = _executable_moves(plan)
        video_moves = [m for m in moves if m.get("media_type") == "video"]
        dests = [os.path.normpath(m["destination"]) for m in video_moves]

        # SAFE contract: the colliding pair is NOT both emitted as executable
        # moves. Either they are in `blocked`/`needs_review`, or at most one
        # executable move targets the contested C400/A001 destination.
        blocked = _plan_field(plan, "blocked", []) or []
        review = _review_items(plan)
        gated = bool(blocked) or bool(review)

        a001_dests = [d for d in dests
                      if d.endswith(os.sep + "A001")]
        # No auto-suffixed sibling ("..._2") may be silently emitted.
        suffixed = [d for d in dests if d.rstrip(os.sep).endswith("A001_2")]

        self.assertTrue(
            gated and not suffixed,
            "duplicate_card was silently auto-suffixed/merged instead of "
            f"being gated. dests={dests} blocked={bool(blocked)} "
            f"review={bool(review)}")
        self.assertLessEqual(
            len(a001_dests), 1,
            "two distinct offloads must not both execute into one A001 dest")

    def test_case_only_destination_difference_is_detected(self):
        """Two cards whose model labels differ only by case ('C400' vs 'c400')
        produce dest paths that are distinct strings but the SAME path on a
        case-insensitive volume. The plan must detect this collision.
        Finding #20.
        """
        fx.make_canon_crm_card(self.job, reel="A001", model="C400",
                               folder_name="A_Selects", embed_date="260203")
        fx.make_canon_crm_card(self.job, reel="B001", model="C400",
                               folder_name="B_Main", embed_date="260203")
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 2)
        # Force a case-only divergence in the model label of the 2nd card.
        cards[1].camera_label = "c400"
        for clip in cards[1].clips:
            clip.camera_type = "c400"
        # Give them the SAME reel so the only difference is label case.
        cards[1].card_id = cards[0].card_id
        plan = build_reorganize_plan(self.job, cards)

        # Collect the two video dests and compare case-insensitively.
        video = [m for m in _executable_moves(plan)
                 if m.get("media_type") == "video"]
        norm = [os.path.normcase(os.path.normpath(m["destination"]))
                for m in video]
        blocked = _plan_field(plan, "blocked", []) or []
        conflicts = _plan_field(plan, "conflicts", []) or []
        # SAFE: the case-insensitive collision is surfaced (blocked/conflict)
        # OR the two never both land as distinct executable case-variant dests.
        case_collision = len(norm) != len(set(norm))
        detected = bool(blocked) or bool(conflicts) or not case_collision
        self.assertTrue(
            detected,
            "case-only destination collision ('C400' vs 'c400') went "
            f"undetected; dests={[m['destination'] for m in video]}")


# ===========================================================================
# Bridge graceful teardown (SIGTERM / atexit)
# ===========================================================================

class BridgeTeardownTests(unittest.TestCase):
    """Contract: on SIGTERM / app quit, the bridge cancels an in-flight reorg
    and joins its non-daemon thread before exiting, so the current move
    finishes and the durable log is flushed. H1 / finding #22.
    """

    def setUp(self):
        import bridge
        self.bridge = bridge
        # Reset teardown state between tests.
        bridge._teardown_done.clear()
        bridge._cancel_reorg.clear()
        self._saved_thread = bridge._reorg_thread

    def tearDown(self):
        self.bridge._reorg_thread = self._saved_thread
        self.bridge._teardown_done.clear()
        self.bridge._cancel_reorg.clear()

    def test_teardown_cancels_and_joins_inflight_reorg(self):
        import threading
        bridge = self.bridge
        started = threading.Event()
        finished = threading.Event()

        def fake_reorg():
            started.set()
            # Simulate execute_reorganize checking the cancel event between moves.
            while not bridge._cancel_reorg.is_set():
                if not bridge._cancel_reorg.wait(timeout=0.01):
                    continue
            finished.set()

        t = threading.Thread(target=fake_reorg, daemon=False)
        bridge._reorg_thread = t
        t.start()
        self.assertTrue(started.wait(1.0), "fake reorg thread did not start")

        # Teardown must set the cancel event and join the thread.
        bridge._graceful_teardown(timeout=5.0)

        self.assertTrue(bridge._cancel_reorg.is_set(),
                        "teardown must signal reorg cancellation")
        self.assertTrue(finished.is_set(),
                        "reorg thread should have observed the cancel and exited")
        self.assertFalse(t.is_alive(), "teardown must join the reorg thread")

    def test_teardown_is_idempotent(self):
        bridge = self.bridge
        bridge._reorg_thread = None
        bridge._graceful_teardown(timeout=0.1)
        self.assertTrue(bridge._teardown_done.is_set())
        # A second call must be a harmless no-op (guarded by _teardown_done).
        bridge._graceful_teardown(timeout=0.1)

    def test_reorg_is_in_streaming_methods_and_non_daemon_intent(self):
        """Sanity: reorg methods are streaming (so they run on a thread) and the
        cancel handler signals the reorg event. Guards the wiring H1 relies on."""
        bridge = self.bridge
        self.assertIn("reorganize_execute", bridge.STREAMING_METHODS)
        self.assertIn("reorganize_undo", bridge.STREAMING_METHODS)
        bridge._cancel_reorg.clear()
        bridge.handle_cancel({})
        self.assertTrue(bridge._cancel_reorg.is_set(),
                        "cancel must also set the reorg cancel event")


if __name__ == "__main__":
    unittest.main()
