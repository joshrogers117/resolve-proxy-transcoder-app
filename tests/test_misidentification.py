"""
Phase 1 — camera misidentification tests.

These assert the DESIRED fail-safe detection behavior after the Phase 1
detector fixes landed in detectors.py. Detectors must:
  - never over-claim ARRI on shared cinema naming / a stray ALE,
  - never drop a clip entirely (a cinema-named .mov must always be SURFACED),
  - probe the Canon MXF header so flattened Canon isn't stolen by ARRI,
  - match ALE rows per-clip (no first-row bleed),
  - apply Resolve second-pass evidence longest-first and never downgrade a
    specific scan-time label, and reject unit-letter / junk strings.

Every test builds a fake card tree of tiny stub files in a tempfile.mkdtemp()
tree and removes it in tearDown. No real media, no path outside the temp dir,
no live Resolve. Scan-time scenarios call classify_media_file(path, {}); the
Resolve-second-pass scenarios call <Detector>.add_resolve_evidence(camera_str,
cam_type, result) directly on a CameraDetectionResult (a pure function). The
needs_review gate is exercised via scan_input_folder + build_reorganize_plan,
mirroring tests/test_safety.py.
"""

import os
import shutil
import tempfile
import unittest

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
from detectors import (
    classify_media_file,
    CameraDetectionResult,
    SonyDetector,
    REDDetector,
    CanonDetector,
    ARRIDetector,
    BlackmagicDetector,
)
from resolve_proxy_transcode import scan_input_folder, build_reorganize_plan
from tests import fixtures as fx


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _first_media(card, exts):
    for root, _dirs, files in os.walk(card):
        for f in sorted(files):
            if os.path.splitext(f)[1].lower() in exts:
                return os.path.join(root, f)
    raise AssertionError(f"no {exts} file under {card}")


def _plan_dict(plan):
    return plan.to_dict() if hasattr(plan, "to_dict") else plan


def _executable_moves(plan):
    moves = _plan_dict(plan).get("moves", []) or []
    out = []
    for m in moves:
        out.append(m if isinstance(m, dict) else {
            "source": m.source,
            "destination": m.destination,
            "media_type": m.media_type,
            "camera_model": m.camera_model,
        })
    return out


def _move_sources(plan):
    return [os.path.normpath(os.path.realpath(m["source"]))
            for m in _executable_moves(plan)]


def _review_sources(plan):
    items = _plan_dict(plan).get("needs_review", []) or []
    srcs = [(it.get("source") if isinstance(it, dict)
             else getattr(it, "source", None)) for it in items]
    return [os.path.normpath(os.path.realpath(s)) for s in srcs if s]


# ===========================================================================
# (a) / (b) — stripped Canon MXF: header probe vs. fail-safe gate
# ===========================================================================

class StrippedCanonMxfTests(unittest.TestCase):
    """Findings #8, #22 — flattened Canon must not be stolen by ARRI."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_canon_")
        self.job = os.path.join(self.root, "ado_5950_spot")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_a_stripped_canon_with_header_classifies_canon(self):
        # (a) cinema-named, no /CONTENTS/CLIPS, no _CANON, no XML, but the MXF
        # header carries 'Canon EOS C400' → Canon_MXF / C400 / strong, NOT ARRI.
        card = fx.make_stripped_canon_mxf_card_with_header(
            self.job, reel="A003", model="C400")
        res = classify_media_file(_first_media(card, {".mxf"}), {})
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "Canon_MXF")
        self.assertEqual(res.camera_label, "C400")
        self.assertEqual(res.confidence, "strong")
        self.assertNotEqual(res.camera_type, "ARRI")

    def test_a_stripped_canon_with_header_routed_not_gated(self):
        # The confident Canon card must reorganize normally (not flagged).
        card = fx.make_stripped_canon_mxf_card_with_header(
            self.job, reel="A003", model="C400")
        cards = scan_input_folder(self.job)
        self.assertTrue(cards)
        plan = build_reorganize_plan(self.job, cards)
        card_real = os.path.normpath(os.path.realpath(cards[0].card_folder))
        self.assertIn(card_real, _move_sources(plan))
        self.assertNotIn(card_real, _review_sources(plan))
        # And it routes into a Canon model folder, never an ARRI/Alexa one.
        for m in _executable_moves(plan):
            comps = os.path.normpath(m["destination"]).lower().split(os.sep)
            self.assertNotIn("arri", comps)
            self.assertFalse(any(c.startswith("alexa") for c in comps),
                             f"Canon routed to ARRI folder: {m['destination']}")

    def test_b_stripped_canon_no_header_not_confident_arri(self):
        # (b) same stripped layout, NO Canon header bytes → must NOT be a
        # confident ARRI claim. Ends up inferred/generic ARRI.
        card = fx.make_stripped_canon_mxf_card(self.job, reel="A004")
        res = classify_media_file(_first_media(card, {".mxf"}), {})
        self.assertIsNotNone(res)
        # No confident model: confidence is weak (not strong/definitive) and
        # the label is a bare ecosystem token, never a specific Alexa model.
        self.assertNotIn(res.confidence, ("strong", "definitive"))
        self.assertEqual(res.camera_label, "ARRI")

    def test_b_stripped_canon_no_header_is_gated(self):
        # The ambiguous card must be needs_review (no executable move) and must
        # NOT be routed into a confident ARRI / Videos/Alexa* folder.
        card = fx.make_stripped_canon_mxf_card(self.job, reel="A004")
        cards = scan_input_folder(self.job)
        self.assertTrue(cards)
        plan = build_reorganize_plan(self.job, cards)
        card_real = os.path.normpath(os.path.realpath(cards[0].card_folder))
        self.assertNotIn(card_real, _move_sources(plan))
        self.assertIn(card_real, _review_sources(plan))
        for m in _executable_moves(plan):
            comps = os.path.normpath(m["destination"]).lower().split(os.sep)
            self.assertFalse(any(c.startswith("alexa") for c in comps),
                             f"ambiguous card routed to Alexa: {m['destination']}")


# ===========================================================================
# (c) / (d) — ARRI ProRes .mov: header model vs. never-dropped survival
# ===========================================================================

class ArriProResMovTests(unittest.TestCase):
    """Findings #3, #5 — ARRI ProRes must resolve from header and never drop."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_arri_")
        self.job = os.path.join(self.root, "ado_5950_spot")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_c_arri_mov_header_resolves_model_strong(self):
        # (c) cinema-named .mov, NO ALE, header has 'ALEXA' → ARRI, a real
        # model label, strong.
        card = fx.make_arri_prores_mov_header_card(
            self.job, reel="A005", model="ALEXA")
        res = classify_media_file(_first_media(card, {".mov"}), {})
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "ARRI")
        self.assertEqual(res.confidence, "strong")
        # A real model label (not the bare ecosystem token).
        self.assertTrue(res.camera_label and res.camera_label != "ARRI")
        self.assertTrue(res.camera_label.lower().startswith("alexa"))

    def test_d_arri_mov_no_signal_is_never_dropped(self):
        # (d) cinema-named .mov, NO ALE, NO header model → MUST still classify
        # (never None): ARRI ecosystem, inferred.
        card = fx.make_arri_prores_noale_card(self.job, reel="A006")
        res = classify_media_file(_first_media(card, {".mov"}), {})
        self.assertIsNotNone(res, "cinema-named .mov must never be dropped")
        self.assertEqual(res.camera_type, "ARRI")
        self.assertEqual(res.confidence, "inferred")

    def test_d_arri_mov_no_signal_survives_scan_and_is_gated(self):
        # The clip must survive into scan results (not silently omitted) and
        # the resulting card must be gated rather than auto-routed.
        card = fx.make_arri_prores_noale_card(self.job, reel="A006")
        cards = scan_input_folder(self.job)
        self.assertTrue(cards, "clip must survive into scan results")
        total_clips = sum(len(c.clips) for c in cards)
        self.assertGreaterEqual(total_clips, 1)
        plan = build_reorganize_plan(self.job, cards)
        card_real = os.path.normpath(os.path.realpath(cards[0].card_folder))
        self.assertNotIn(card_real, _move_sources(plan))
        self.assertIn(card_real, _review_sources(plan))

    def test_hole1_bare_alexa_token_no_anchor_is_not_confident_arri(self):
        # HOLE 1 (strict): a NON-ARRI cinema-named .mxf whose header has a bare
        # 'ALEXA' byte run but NO ARRI maker anchor must NOT be a confident
        # (strong/definitive) ARRI claim — it is indistinguishable from a look
        # name in a graded file, so it must be downgraded to inferred and routed
        # to review, never auto-moved into Videos/Alexa*/.
        card = fx.make_fake_alexa_token_card(self.job, reel="A007")
        res = classify_media_file(_first_media(card, {".mxf"}), {})
        self.assertIsNotNone(res, "must not be dropped")
        self.assertNotIn(
            res.confidence, ("strong", "definitive"),
            f"bare ALEXA token without ARRI maker bytes must not be a confident "
            f"ARRI claim (got {res.confidence}/{res.camera_label})")
        # And it must be gated, never an executable move.
        cards = scan_input_folder(self.job)
        self.assertTrue(cards)
        plan = build_reorganize_plan(self.job, cards)
        card_real = os.path.normpath(os.path.realpath(cards[0].card_folder))
        self.assertNotIn(card_real, _move_sources(plan))
        self.assertIn(card_real, _review_sources(plan))


# ===========================================================================
# (e) — stray ALE must not let ARRI hijack Sony / Blackmagic
# ===========================================================================

class StrayAleOverClaimTests(unittest.TestCase):
    """Finding #2 — a project-wide ALE next to non-ARRI media must not make
    those clips confidently ARRI."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_stray_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_e_sony_clip_with_stray_ale_stays_sony(self):
        card = fx.make_sony_m4root_card(
            self.root, reel="C003", model="ILME-FX3", folder_name="SonyE")
        fx.drop_stray_ale(card, name="shoot.ale", camera_model=None)
        res = classify_media_file(_first_media(card, {".mp4"}), {})
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "Sony")
        self.assertNotEqual(res.camera_type, "ARRI")

    def test_e_blackmagic_mov_with_stray_ale_stays_blackmagic(self):
        card = fx.make_blackmagic_mov_card(
            self.root, reel="A001C001", model=b"BMPCC 6K Pro",
            folder_name="BMDE")
        fx.drop_stray_ale(card, name="shoot.ale", camera_model=None)
        res = classify_media_file(_first_media(card, {".mov"}), {})
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "Blackmagic")
        self.assertNotEqual(res.camera_type, "ARRI")

    def test_e_stray_ale_arri_evidence_only_inferred_and_loses(self):
        # If any ARRI evidence is collected at all, it must be only 'inferred'
        # (never strong/definitive) so it loses to the Sony path-structure
        # definitive evidence.
        card = fx.make_sony_m4root_card(
            self.root, reel="C004", model="ILME-FX3", folder_name="SonyE2")
        fx.drop_stray_ale(card, name="shoot.ale", camera_model=None)
        res = classify_media_file(_first_media(card, {".mp4"}), {})
        arri_ev = [e for e in res.evidence if e.camera_type == "ARRI"]
        for e in arri_ev:
            self.assertEqual(e.confidence, "inferred",
                             "stray-ALE ARRI evidence must be at most inferred")
        self.assertEqual(res.camera_type, "Sony")


# ===========================================================================
# (f) — mixed-camera ALE: per-clip matching, no first-row bleed
# ===========================================================================

class MixedAleTests(unittest.TestCase):
    """Finding #4 — a consolidated ALE must resolve each clip to its OWN row."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_mixale_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_f_each_clip_resolves_to_its_own_ale_row(self):
        # Row A001C001 -> ALEXA 35, row A001C002 -> AMIRA.
        card = fx.make_mixed_ale_card(
            self.root, reel="A001", models=("ALEXA 35", "AMIRA"),
            folder_name="MixedF")
        ctx = {}
        results = {}
        for name in sorted(os.listdir(card)):
            if name.lower().endswith(".mxf"):
                r = classify_media_file(os.path.join(card, name), ctx)
                results[name] = r
        c001 = next(r for n, r in results.items() if n.startswith("A001C001"))
        c002 = next(r for n, r in results.items() if n.startswith("A001C002"))
        self.assertEqual(c001.camera_type, "ARRI")
        self.assertEqual(c001.camera_label, "Alexa 35")
        self.assertEqual(c002.camera_type, "ARRI")
        self.assertEqual(c002.camera_label, "Amira",
                         "AMIRA clip must NOT inherit the first ALE row "
                         "(Alexa 35) — finding #4 first-row bleed")


# ===========================================================================
# (g) / (h) — Resolve second-pass evidence: longest-first, no downgrade
# ===========================================================================

class ResolveSecondPassTests(unittest.TestCase):
    """Findings #0, #9 — add_resolve_evidence must use longest-first matching
    and never downgrade a specific scan-time label."""

    def test_g_sony_resolve_longest_first_fx30_not_fx3(self):
        res = CameraDetectionResult(
            camera_type="Sony", camera_label="Sony", confidence="definitive")
        changed = SonyDetector().add_resolve_evidence("ILME-FX30", "Sony", res)
        self.assertTrue(changed)
        self.assertEqual(res.camera_label, "FX30",
                         "ILME-FX30 must not be shadowed by ILME-FX3")

    def test_h_red_resolve_does_not_downgrade_specific_label(self):
        res = CameraDetectionResult(
            camera_type="RED", camera_label="V-Raptor XL X",
            confidence="definitive")
        REDDetector().add_resolve_evidence("RED V-RAPTOR", "RED", res)
        self.assertEqual(res.camera_label, "V-Raptor XL X",
                         "a generic 'V-RAPTOR' Resolve string must not "
                         "downgrade the specific 'V-Raptor XL X' label")


# ===========================================================================
# (i) — CRM header junk after the model must not become a garbage label
# ===========================================================================

class CrmHeaderJunkTests(unittest.TestCase):
    """Finding #6 — a 'Canon EOS C400' header followed by non-NUL junk must
    yield a clean short token or the generic Canon fallback, never garbage."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_crmjunk_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _make_junk_crm(self, header_bytes):
        clips = fx._mkdir(os.path.join(
            self.root, "CanonJ", "CONTENTS", "CLIPS001"))
        path = os.path.join(clips, "A001C001_260203N5_CANON.CRM")
        fx._write_bytes(path, header_bytes)
        return path

    def _assert_safe_label(self, label):
        self.assertIsNotNone(label)
        s = str(label)
        # Never a long/garbage string — bounded and a single clean token.
        self.assertLessEqual(len(s), 20, f"label too long / garbage: {s!r}")
        self.assertNotIn(" ", s, f"label has a spaces-run / junk: {s!r}")
        self.assertEqual(os.path.basename(s), s,
                         f"label not a single path component: {s!r}")

    def test_i_crm_model_followed_by_junk_is_clean_or_generic(self):
        header = (b"RAW\x00Canon EOS C400!!garbage\xff\xfe lots of trailing "
                  b"firmware and serial bytes here zzzzzzzz\x00")
        res = classify_media_file(self._make_junk_crm(header), {})
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "Canon_CRM")
        self._assert_safe_label(res.camera_label)
        # Acceptable: clean 'C400' OR the generic 'Canon_CRM' fallback.
        self.assertIn(res.camera_label, ("C400", "Canon_CRM"))

    def test_i_crm_runon_header_does_not_leak_into_label(self):
        # A long run-on header (no early NUL) must not become the label.
        res = classify_media_file(
            _first_media(
                fx.make_canon_crm_card_long_header(self.root, reel="A002",
                                                   folder_name="CanonLong"),
                {".crm"}),
            {})
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "Canon_CRM")
        self._assert_safe_label(res.camera_label)


# ===========================================================================
# (j) — Sony clip-XML hijack guard
# ===========================================================================

class SonyClipXmlGuardTests(unittest.TestCase):
    """Finding #28 — a same-stem {stem}M01.XML is Sony evidence ONLY when it is
    a genuine Sony NonRealTimeMeta document."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_sonyxml_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_j_foreign_m01_xml_not_claimed_sony(self):
        card = fx.make_mxf_with_foreign_m01_xml(self.root, reel="A001")
        res = classify_media_file(_first_media(card, {".mxf"}), {})
        self.assertIsNotNone(res)
        self.assertNotEqual(res.camera_type, "Sony",
                            "a non-Sony {stem}M01.XML must not hijack the clip")

    def test_j_real_sony_nrt_xml_resolves_model(self):
        card = fx.make_sony_clipxml_only(
            self.root, reel="C002", model="ILME-FX30")
        res = classify_media_file(_first_media(card, {".mp4"}), {})
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "Sony")
        self.assertEqual(res.camera_label, "FX30")


# ===========================================================================
# Junk-rejection guard — a unit-letter Resolve string must not overwrite
# ===========================================================================

class UnitLetterRejectionGuardTests(unittest.TestCase):
    """Finding #16 — a single-letter raw Resolve camera string ('A') must NOT
    overwrite a generic ecosystem label in ANY detector's second pass."""

    def _assert_not_overwritten(self, detector, ecosystem, generic_label):
        res = CameraDetectionResult(
            camera_type=ecosystem, camera_label=generic_label,
            confidence="definitive")
        detector.add_resolve_evidence("A", ecosystem, res)
        self.assertEqual(
            res.camera_label, generic_label,
            f"{type(detector).__name__} accepted unit-letter 'A' as a model")

    def test_sony_rejects_unit_letter(self):
        self._assert_not_overwritten(SonyDetector(), "Sony", "Sony")

    def test_red_rejects_unit_letter(self):
        self._assert_not_overwritten(REDDetector(), "RED", "RED")

    def test_canon_rejects_unit_letter(self):
        self._assert_not_overwritten(CanonDetector(), "Canon_MXF", "Canon_MXF")

    def test_arri_rejects_unit_letter(self):
        self._assert_not_overwritten(ARRIDetector(), "ARRI", "ARRI")

    def test_blackmagic_rejects_unit_letter(self):
        self._assert_not_overwritten(
            BlackmagicDetector(), "Blackmagic", "Blackmagic")


if __name__ == "__main__":
    unittest.main()
