"""
Phase 5A regression tests — user camera-assignment flow.

build_reorganize_plan(input, cards, assignments=[{source, camera_label,
confirm?}]) lets a user resolve a needs_review / blocked card by naming its
camera. The "source" key is the card's card_folder. Behaviors guarded here:

  1. An assigned needs_review card becomes an EXECUTABLE video move routed to
     Videos/<assigned label>/, and is no longer in plan.needs_review.
  2. The user label is SANITIZED before it becomes a path component — no '..'
     traversal, a single safe Videos/<label> segment (findings #6 #7 #16 #60).
  3. Collision re-check runs AFTER assignment: two distinct same-identity
     offloads BOTH assigned the SAME model are NOT both moved (still blocked);
     assigned DIFFERENT models, both move to distinct destinations.
  4. confirm=True overrides the offload-identity block, BUT if both offloads
     still resolve to the SAME on-disk destination they remain blocked
     (duplicate-destination) — confirming identity never silently merges paths.

Assertions are representation-independent (move sources / executable moves /
blocked / needs_review). Nothing here touches real media: every test builds a
fake card tree of tiny stub files in a tempfile.mkdtemp() tree, torn down after.
"""

import os
import shutil
import tempfile
import unittest

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
from resolve_proxy_transcode import scan_input_folder, build_reorganize_plan
from tests import fixtures as fx


# ---------------------------------------------------------------------------
# plan helpers (mirror tests/test_reorg_safety.py / test_proxy_scan.py)
# ---------------------------------------------------------------------------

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


def _real(path):
    return os.path.normpath(os.path.realpath(path))


def _move_sources(plan):
    return [_real(m["source"]) for m in _executable_moves(plan)]


def _video_moves(plan):
    return [m for m in _executable_moves(plan) if m.get("media_type") == "video"]


def _review_sources(plan):
    items = _plan_field(plan, "needs_review", []) or []
    srcs = [(it.get("source") if isinstance(it, dict)
             else getattr(it, "source", None)) for it in items]
    return [_real(s) for s in srcs if s]


def _blocked_items(plan):
    return _plan_field(plan, "blocked", []) or []


def _blocked_sources(plan):
    srcs = [(b.get("source") if isinstance(b, dict)
             else getattr(b, "source", None)) for b in _blocked_items(plan)]
    return [_real(s) for s in srcs if s]


def _blocked_reasons_for(plan, source):
    out = []
    for b in _blocked_items(plan):
        s = b.get("source") if isinstance(b, dict) else getattr(b, "source", None)
        if s and _real(s) == _real(source):
            out.append((b.get("reason") if isinstance(b, dict)
                        else getattr(b, "reason", "")) or "")
    return out


def _dest_components(dest):
    return os.path.normpath(dest).split(os.sep)


def _videos_segment(dest):
    comps = _dest_components(dest)
    if "Videos" in comps:
        i = comps.index("Videos")
        if i + 1 < len(comps):
            return comps[i + 1]
    return None


# ===========================================================================
# 1) Assignment resolves a needs_review card into an executable move
# ===========================================================================

class AssignmentResolvesReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_assign_")
        self.job = os.path.join(self.root, "ado_5950_spot")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_unassigned_generic_sony_is_needs_review(self):
        # Baseline: an unmodeled Sony card gates (no executable move).
        fx.make_sony_unmodeled_card(self.job, reel="C001", folder_name="Untitled")
        cards = scan_input_folder(self.job)
        self.assertTrue(cards)
        self.assertTrue(cards[0].needs_review)
        plan = build_reorganize_plan(self.job, cards)
        self.assertEqual(len(_video_moves(plan)), 0)
        self.assertTrue(_review_sources(plan))

    def test_assignment_produces_executable_move_to_assigned_label(self):
        fx.make_sony_unmodeled_card(self.job, reel="C001", folder_name="Untitled")
        cards = scan_input_folder(self.job)
        card_folder = cards[0].card_folder  # the assignment "source" key
        self.assertTrue(cards[0].needs_review)

        plan = build_reorganize_plan(
            self.job, cards,
            assignments=[{"source": card_folder, "camera_label": "FX3"}])

        # The card now produces an executable video move...
        self.assertIn(
            _real(card_folder), _move_sources(plan),
            "assigned card did not become an executable move")
        # ...routed to Videos/FX3/, and is no longer in needs_review.
        moved = [m for m in _video_moves(plan)
                 if _real(m["source"]) == _real(card_folder)]
        self.assertEqual(len(moved), 1)
        self.assertEqual(_videos_segment(moved[0]["destination"]), "FX3")
        self.assertNotIn(_real(card_folder), _review_sources(plan))

    def test_assignment_dict_form_keyed_by_source(self):
        # The dict form {source: {camera_label: ...}} must work identically.
        fx.make_sony_unmodeled_card(self.job, reel="C001", folder_name="Untitled")
        cards = scan_input_folder(self.job)
        cf = cards[0].card_folder
        plan = build_reorganize_plan(
            self.job, cards, assignments={cf: {"camera_label": "FX6"}})
        moved = [m for m in _video_moves(plan)
                 if _real(m["source"]) == _real(cf)]
        self.assertEqual(len(moved), 1)
        self.assertEqual(_videos_segment(moved[0]["destination"]), "FX6")


# ===========================================================================
# 2) Assignment label is sanitized into a single safe path component
# ===========================================================================

class AssignmentSanitizeTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_assign_san_")
        self.job = os.path.join(self.root, "ado_5950_spot")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_traversal_label_is_sanitized(self):
        fx.make_sony_unmodeled_card(self.job, reel="C001", folder_name="Untitled")
        cards = scan_input_folder(self.job)
        cf = cards[0].card_folder
        plan = build_reorganize_plan(
            self.job, cards,
            assignments=[{"source": cf, "camera_label": "FX3/../../evil"}])

        moved = [m for m in _video_moves(plan)
                 if _real(m["source"]) == _real(cf)]
        self.assertEqual(len(moved), 1, "assigned card must still move")
        dest = moved[0]["destination"]
        comps = _dest_components(dest)

        # No traversal / separators leaked into the path.
        self.assertNotIn("..", comps,
                         f"path traversal leaked into destination: {dest}")
        # The Videos/<label> segment is a single, safe component (not "evil"
        # smuggled up the tree, not containing a slash).
        seg = _videos_segment(dest)
        self.assertIsNotNone(seg, f"no Videos/<label> segment in {dest}")
        self.assertEqual(os.path.basename(seg), seg,
                         f"label segment is not a single path component: {seg!r}")
        self.assertNotIn("/", seg)
        self.assertNotIn("\\", seg)
        # The destination must remain under the plan root (no escape).
        root_path = _plan_field(plan, "root_path")
        self.assertTrue(
            _real(dest).startswith(_real(root_path) + os.sep),
            f"sanitized destination escaped the plan root: {dest}")


# ===========================================================================
# 3) Collision recheck AFTER assignment
# ===========================================================================

class AssignmentCollisionRecheckTests(unittest.TestCase):
    """Two distinct offloads of the SAME card identity (same reel) in different
    folders. Assigning them the SAME model leaves them an offload collision
    (blocked); assigning DIFFERENT models routes both to distinct destinations.
    """

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_assign_coll_")
        self.job = os.path.join(self.root, "ado_5950_spot")
        self.videos = os.path.join(self.job, "Videos")
        os.makedirs(self.videos)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _two_offloads(self):
        # Two A001 Canon CRM offloads in distinct parents, distinct folder
        # leaves (so a DIFFERENT-model assignment yields distinct on-disk dests).
        fx.make_canon_crm_card(os.path.join(self.videos, "d1"), reel="A001",
                               model="C400", folder_name="A_alpha",
                               embed_date="260203")
        fx.make_canon_crm_card(os.path.join(self.videos, "d2"), reel="A001",
                               model="C400", folder_name="A_beta",
                               embed_date="260203")
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 2, "expected two distinct A001 offloads")
        return cards, sorted(c.card_folder for c in cards)

    def test_same_model_assignment_stays_blocked(self):
        cards, folders = self._two_offloads()
        plan = build_reorganize_plan(self.job, cards, assignments=[
            {"source": folders[0], "camera_label": "C400"},
            {"source": folders[1], "camera_label": "C400"}])

        # Neither distinct offload may execute (identity collision survives the
        # assignment — they'd be two distinct media sets of one reel).
        srcs = _move_sources(plan)
        for f in folders:
            self.assertNotIn(
                _real(f), srcs,
                "two same-identity offloads assigned the SAME model both became "
                "executable moves (silent merge risk)")
        # Both surfaced as blocked.
        for f in folders:
            self.assertIn(_real(f), _blocked_sources(plan))

    def test_different_model_assignment_routes_to_distinct_dests(self):
        cards, folders = self._two_offloads()
        plan = build_reorganize_plan(self.job, cards, assignments=[
            {"source": folders[0], "camera_label": "C400"},
            {"source": folders[1], "camera_label": "C300"}])

        srcs = _move_sources(plan)
        for f in folders:
            self.assertIn(_real(f), srcs,
                          "differently-assigned offload was not made executable")
        moves = {_real(m["source"]): m for m in _video_moves(plan)}
        d0 = moves[_real(folders[0])]["destination"]
        d1 = moves[_real(folders[1])]["destination"]
        # Distinct destinations, and each routed under its assigned model.
        self.assertNotEqual(_real(d0), _real(d1),
                            "different-model assignments collapsed to one dest")
        self.assertEqual({_videos_segment(d0), _videos_segment(d1)},
                         {"C400", "C300"})


# ===========================================================================
# 4) confirm flag overrides offload-identity block, but never merges paths
# ===========================================================================

class AssignmentConfirmTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_assign_confirm_")
        self.job = os.path.join(self.root, "ado_5950_spot")
        self.videos = os.path.join(self.job, "Videos")
        os.makedirs(self.videos)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_confirm_overrides_identity_block_when_dests_distinct(self):
        # Same reel, SAME model, but DISTINCT folder leaves → distinct on-disk
        # destinations. confirm=True lets the user route both.
        fx.make_canon_crm_card(os.path.join(self.videos, "d1"), reel="A001",
                               model="C400", folder_name="A_alpha",
                               embed_date="260203")
        fx.make_canon_crm_card(os.path.join(self.videos, "d2"), reel="A001",
                               model="C400", folder_name="A_beta",
                               embed_date="260203")
        cards = scan_input_folder(self.job)
        folders = sorted(c.card_folder for c in cards)

        plan = build_reorganize_plan(self.job, cards, assignments=[
            {"source": folders[0], "camera_label": "C400", "confirm": True},
            {"source": folders[1], "camera_label": "C400", "confirm": True}])

        srcs = _move_sources(plan)
        for f in folders:
            self.assertIn(
                _real(f), srcs,
                "confirm=True did not override the offload-identity block for a "
                "card with a distinct on-disk destination")
        moves = {_real(m["source"]): m["destination"] for m in _video_moves(plan)}
        self.assertNotEqual(_real(moves[_real(folders[0])]),
                            _real(moves[_real(folders[1])]),
                            "confirmed offloads collapsed to one destination")

    def test_confirm_still_blocks_when_dests_collide(self):
        # Same reel, SAME model, SAME folder leaf → both resolve to the SAME
        # on-disk destination. Even with confirm=True this must NOT silently
        # merge: it remains blocked (duplicate-destination).
        fx.make_canon_crm_card(os.path.join(self.videos, "d1"), reel="A001",
                               model="C400", folder_name="A001",
                               embed_date="260203")
        fx.make_canon_crm_card(os.path.join(self.videos, "d2"), reel="A001",
                               model="C400", folder_name="A001",
                               embed_date="260203")
        cards = scan_input_folder(self.job)
        folders = sorted(c.card_folder for c in cards)

        plan = build_reorganize_plan(self.job, cards, assignments=[
            {"source": folders[0], "camera_label": "C400", "confirm": True},
            {"source": folders[1], "camera_label": "C400", "confirm": True}])

        # No executable move (no silent path merge), and no two moves share a
        # destination.
        srcs = _move_sources(plan)
        for f in folders:
            self.assertNotIn(
                _real(f), srcs,
                "confirmed same-destination offloads silently merged onto one "
                "path")
        dests = [_real(m["destination"]) for m in _video_moves(plan)]
        self.assertEqual(len(dests), len(set(dests)),
                         "two executable moves share one destination")
        # Surfaced as a duplicate-destination block (not a silent drop).
        for f in folders:
            reasons = _blocked_reasons_for(plan, f)
            self.assertTrue(reasons, f"offload {f} not surfaced in blocked")
            self.assertTrue(
                any("duplicate-destination" in r for r in reasons),
                f"expected a duplicate-destination block reason, got {reasons}")


if __name__ == "__main__":
    unittest.main()
