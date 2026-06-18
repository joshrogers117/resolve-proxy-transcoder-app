"""
Phase 5C long-tail regressions — card-naming / self-nesting / id-fallback.

These guard plan- and scan-level Phase 5C fixes that don't fit the pure
detector tests in test_detection.py:

  #65 _get_clean_card_name must keep distinct names: a clip-named folder
      "A7C001_x" (label "A7") must NOT collapse to a bare card_id, and folder
      "A7" vs label "A7S3" must stay distinct (no over-collapse in either
      direction).
  #67 a single flat folder that scans as one whole-drive card yields NO
      executable moves — the self-nested move is blocked, not executed.
  #76 two sibling card folders that fall to the parent-name card_id fallback
      get DISTINCT card_ids (not both truncated to a shared prefix).

Representation-independent assertions (move sources / blocked / distinct
destinations). Nothing here touches real media.
"""

import os
import shutil
import tempfile
import unittest

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
import resolve_proxy_transcode as engine
from resolve_proxy_transcode import scan_input_folder, build_reorganize_plan
from tests import fixtures as fx
from pathlib import Path


def _real(path):
    return os.path.normpath(os.path.realpath(path))


def _plan_dict(plan):
    return plan.to_dict() if hasattr(plan, "to_dict") else plan


def _plan_field(plan, name, default=None):
    d = _plan_dict(plan)
    return d[name] if name in d else getattr(plan, name, default)


def _executable_moves(plan):
    moves = _plan_field(plan, "moves", []) or []
    out = []
    for m in moves:
        out.append(m if isinstance(m, dict) else {
            "source": m.source, "destination": m.destination,
            "media_type": m.media_type, "camera_model": m.camera_model,
        })
    return out


def _move_sources(plan):
    return [_real(m["source"]) for m in _executable_moves(plan)]


def _blocked_items(plan):
    return _plan_field(plan, "blocked", []) or []


def _blocked_sources(plan):
    srcs = [(b.get("source") if isinstance(b, dict)
             else getattr(b, "source", None)) for b in _blocked_items(plan)]
    return [_real(s) for s in srcs if s]


# ===========================================================================
# #65 — _get_clean_card_name keeps distinct names (no over-collapse)
# ===========================================================================

class CleanCardNameTests(unittest.TestCase):
    """_get_clean_card_name must collapse a folder onto its card_id ONLY for a
    genuine "{Model}{sep}{DIT-suffix}" pattern — never for a clip-named folder
    or a short label that is a prefix of the folder name (finding #65)."""

    def _clean(self, folder_name, card_id, label):
        return engine._get_clean_card_name(
            Path("/tmp/whatever") / folder_name, card_id, label)

    def test_clip_named_folder_not_collapsed(self):
        # "A7C001_x" with label "A7": model immediately followed by a clip token
        # (no separator) — must be KEPT, not collapsed onto the card_id.
        out = self._clean("A7C001_x", card_id="X001", label="A7")
        self.assertEqual(
            out, "A7C001_x",
            "clip-named folder 'A7C001_x' was over-collapsed onto the card_id "
            "(finding #65) — distinct cards would merge")

    def test_short_label_does_not_swallow_longer_folder(self):
        # Folder "A7" with label "A7S3": the reverse cl.startswith(fn) direction
        # must NOT collapse "A7" onto the card_id.
        out = self._clean("A7", card_id="X001", label="A7S3")
        self.assertEqual(out, "A7",
                         "2-char folder 'A7' wrongly collapsed under label "
                         "'A7S3' (finding #65)")

    def test_two_distinct_cards_keep_distinct_clean_names(self):
        # The end-to-end intent: an "A7" card and an "A7S3" card must not both
        # reduce to the same name.
        a = self._clean("A7C001_x", card_id="X001", label="A7")
        b = self._clean("A7S3_Day2", card_id="X002", label="A7S3")
        self.assertNotEqual(a, b,
                            "two distinct bodies collapsed to the same clean "
                            "card name (finding #65)")

    def test_genuine_dit_suffix_still_collapses(self):
        # The fix must NOT disable the legit collapse: "{Model}_{suffix}" with a
        # real separator still reduces to the card_id reel.
        out = self._clean("FX9_Day1", card_id="A001", label="FX9")
        self.assertEqual(out, "A001",
                         "genuine '{Model}_{suffix}' DIT folder no longer "
                         "collapses (over-correction of #65)")

    def test_distinct_clip_named_offloads_yield_distinct_destinations(self):
        # End-to-end via the plan: two BRAW offloads with clip-named folders for
        # the same body must keep distinct destinations (no name collapse/merge).
        root = tempfile.mkdtemp(prefix="ptx_65_")
        try:
            job = os.path.join(root, "ado_5950_spot")
            videos = os.path.join(job, "Videos")
            os.makedirs(videos)
            # Two distinct BRAW offloads, distinct clip-named folders.
            fx.make_braw_card(os.path.join(videos, "d1"), reel="A001",
                              model=b"URSA Cine 12K LF", folder_name="A7C001_day1")
            fx.make_braw_card(os.path.join(videos, "d2"), reel="B001",
                              model=b"URSA Cine 12K LF", folder_name="A7C002_day2")
            cards = scan_input_folder(job)
            self.assertEqual(len(cards), 2)
            plan = build_reorganize_plan(job, cards)
            dests = [_real(m["destination"]) for m in _executable_moves(plan)
                     if m.get("media_type") == "video"]
            self.assertEqual(len(dests), 2, "both offloads should move")
            self.assertEqual(len(set(dests)), 2,
                             "distinct clip-named offloads collapsed to one "
                             "destination (finding #65)")
        finally:
            shutil.rmtree(root, ignore_errors=True)


# ===========================================================================
# #67 — single flat folder (input IS the card) → self-nested move blocked
# ===========================================================================

class SelfNestedMoveTests(unittest.TestCase):
    """When the scan target IS a single card folder, anti-nesting sets the reorg
    root to the input dir, so the card's destination lands inside the card
    itself. That self-nested move must be BLOCKED (os.rename into own subtree
    fails mid-run), not executed (finding #67)."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_67_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_single_flat_card_yields_no_executable_moves(self):
        # Point the app directly AT a single card folder.
        card = fx.make_canon_crm_card(self.root, reel="A001", model="C400",
                                      folder_name="A001")
        cards = scan_input_folder(card)
        self.assertTrue(cards, "the card itself should scan")
        plan = build_reorganize_plan(card, cards)

        # No executable move (a self-nested rename would corrupt the card).
        self.assertEqual(
            _move_sources(plan), [],
            "a single flat card folder produced an executable (self-nested) "
            "move (finding #67)")
        # The card is surfaced as blocked, not silently dropped.
        self.assertIn(_real(card), _blocked_sources(plan))
        reasons = " ".join(
            (b.get("reason", "") if isinstance(b, dict)
             else getattr(b, "reason", "")) for b in _blocked_items(plan))
        self.assertIn("self-nested", reasons,
                      f"expected a self-nested block reason, got: {reasons!r}")


# ===========================================================================
# #76 — parent-name card_id fallback keeps distinct siblings distinct
# ===========================================================================

class FallbackCardIdTests(unittest.TestCase):
    """When a clip filename yields no standard card_id, the engine falls back to
    the parent folder name. Two siblings ("CARD_ALPHA"/"CARD_BETA") must get
    DISTINCT card_ids — not both truncated to a shared 4-char prefix ("CARD"),
    which would conflate two separate cards (finding #76)."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_76_")
        self.job = os.path.join(self.root, "ado_5950_spot")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_distinct_parents_yield_distinct_card_ids(self):
        fx.make_fallback_id_card(self.job, folder_name="CARD_ALPHA")
        fx.make_fallback_id_card(self.job, folder_name="CARD_BETA")
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 2, "expected two distinct fallback cards")
        ids = sorted(c.card_id for c in cards)
        self.assertEqual(len(set(ids)), 2,
                         f"two distinct sibling cards collapsed to one card_id "
                         f"(finding #76): {ids}")
        # And specifically not both truncated to a shared "CARD" prefix.
        self.assertNotEqual(ids[0], ids[1])
        for cid in ids:
            self.assertNotEqual(cid, "CARD",
                                "card_id was truncated to the shared 'CARD' "
                                "prefix (finding #76)")

    def test_distinct_card_ids_yield_distinct_destinations(self):
        # End-to-end: distinct card_ids must produce distinct move destinations.
        fx.make_fallback_id_card(self.job, folder_name="CARD_ALPHA")
        fx.make_fallback_id_card(self.job, folder_name="CARD_BETA")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        video = [m for m in _executable_moves(plan)
                 if m.get("media_type") == "video"]
        dests = [_real(m["destination"]) for m in video]
        self.assertEqual(len(dests), 2, "both fallback cards should move")
        self.assertEqual(len(set(dests)), 2,
                         "distinct fallback cards collapsed to one destination "
                         "(finding #76)")


if __name__ == "__main__":
    unittest.main()
