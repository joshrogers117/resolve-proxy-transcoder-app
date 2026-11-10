"""
Canon C400 / C50 (and C80) identification across every recording format.

Fixtures mirror real in-camera cards (see fixtures.make_canon_cinema_card):
Cinema RAW Light .CRM in CRM/REEL_xxxx, XF-AVC S / XF-HEVC S .MP4 in
XFVC/REEL_xxxx, XF-AVC .MXF in CONTENTS/CLIPS001. Real C400 CRM, C400 MXF and
C50 MP4 cards were checked by hand against this code; C50 CRM had no real
sample yet, so its header is synthesized from the C400 layout.

Also guards model-number boundaries: 'EOS C50' must not claim a C500,
'EOS C70' a C700, 'EOS R5' an R50.
"""

import os
import shutil
import tempfile
import unittest

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
from detectors import (
    CameraDetectionResult,
    CanonDetector,
    classify_media_file,
)
from resolve_proxy_transcode import build_reorganize_plan, scan_input_folder
from tests import fixtures as fx


def _media(card, exts):
    out = []
    for root, _dirs, files in os.walk(card):
        for f in sorted(files):
            if os.path.splitext(f)[1].lower() in exts:
                out.append(os.path.join(root, f))
    if not out:
        raise AssertionError(f"no {exts} file under {card}")
    return out


class CanonCinemaClassifyTests(unittest.TestCase):
    """classify_media_file on each format, per body."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_canon_")
        self.ctx = {}

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _check(self, path, camera_type, label, confidence="definitive"):
        res = classify_media_file(path, self.ctx)
        self.assertIsNotNone(res, path)
        self.assertEqual(res.camera_type, camera_type)
        self.assertEqual(res.camera_label, label)
        self.assertEqual(res.confidence, confidence)
        return res

    def test_crm_per_body(self):
        for model in ("C400", "C50", "C80"):
            with self.subTest(model=model):
                card = fx.make_canon_cinema_card(
                    os.path.join(self.root, model), model=model, crm=1)
                res = self._check(_media(card, {".crm"})[0],
                                  "Canon_CRM", model)
                self.assertTrue(any(f"Canon EOS {model}" in e.source
                                    for e in res.evidence))

    def test_crm_model_past_first_512_bytes(self):
        # The C400 model string sits at byte 412; a longer firmware box on
        # another body/firmware must not push it out of the read window.
        card = fx.make_canon_cinema_card(self.root, model="C50", crm=1,
                                         crm_model_offset=900)
        self._check(_media(card, {".crm"})[0], "Canon_CRM", "C50")

    def test_xfvc_mp4_per_body(self):
        for model in ("C400", "C50", "C80"):
            with self.subTest(model=model):
                card = fx.make_canon_cinema_card(
                    os.path.join(self.root, model), model=model, xfvc=1)
                self._check(_media(card, {".mp4"})[0], "Canon_MP4", model)

    def test_xfavc_mxf_per_body(self):
        for model in ("C400", "C50", "C80"):
            with self.subTest(model=model):
                card = fx.make_canon_cinema_card(
                    os.path.join(self.root, model), model=model, mxf=1)
                res = self._check(_media(card, {".mxf"})[0],
                                  "Canon_MXF", model)
                # Real NewsML sidecars carry no model, so the label must be
                # credited to INDEX.MIF, not the XML.
                sources = [e.source for e in res.evidence if e.camera_label]
                self.assertIn(f"INDEX.MIF: {model}", sources)

    def test_mxf_without_mif_every_clip_gets_header_model(self):
        # No INDEX.MIF + model-less XML: every clip (not only the first) must
        # fall through to the MXF header.
        card = fx.make_canon_cinema_card(self.root, model="C400", mxf=3,
                                         with_mif=False)
        for path in _media(card, {".mxf"}):
            res = self._check(path, "Canon_MXF", "C400")
            self.assertIn("MXF header: C400",
                          [e.source for e in res.evidence])


class CanonCinemaScanTests(unittest.TestCase):
    """Full scan + dry-run reorg plan on real-layout cards."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_canon_scan_")
        self.job = os.path.join(self.root, "ado_6119_max-backup")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _single_card(self, model):
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 1, [c.card_folder for c in cards])
        card = cards[0]
        self.assertEqual(card.camera_label, model)
        self.assertFalse(card.needs_review, card.review_reason)
        self.assertEqual({c.camera_type for c in card.clips}, {model})
        return cards, card

    def _dest(self, cards, card):
        plan = build_reorganize_plan(self.job, cards).to_dict()
        self.assertFalse(plan.get("needs_review"), plan.get("needs_review"))
        self.assertFalse(plan.get("blocked"), plan.get("blocked"))
        src = os.path.realpath(str(card.card_folder))
        dests = [m["destination"] for m in plan["moves"]
                 if os.path.realpath(m["source"]) == src]
        self.assertEqual(len(dests), 1, plan["moves"])
        return os.path.relpath(dests[0], plan["root_path"])

    def test_c400_crm_plus_xfvc_card(self):
        # Matches the real MAX card: 3 CRM + 1 XF-AVC S MP4 on one card.
        fx.make_canon_cinema_card(self.job, model="C400", crm=3, xfvc=1)
        cards, card = self._single_card("C400")
        self.assertEqual(len(card.clips), 4)
        self.assertEqual(card.card_id, "D0001")
        self.assertEqual(self._dest(cards, card),
                         os.path.join("20261110", "Videos", "C400",
                                      "CanonD_0001"))

    def test_c400_xfavc_mxf_card(self):
        # Real layout: Videos/20251015/C400/A004_ado_6006_20251015/CanonA_0004
        parent = os.path.join(self.job, "20251015", "C400",
                              "A004_ado_6006_20251015")
        fx.make_canon_cinema_card(parent, model="C400", letter="A",
                                  reel=4, mxf=2, date="251015")
        cards, card = self._single_card("C400")
        self.assertEqual(self._dest(cards, card),
                         os.path.join("20251015", "Videos", "C400",
                                      "CanonA_0004"))

    def test_misclocked_xfavc_card_keeps_dit_folder_date(self):
        # Real C400 B-cam: body clock reset to 2024-01-02, so clip names say
        # B_0001C001A240102_… but the DIT filed it under 20251015. The dated
        # folder must win for XF-AVC (format letter A), not the camera clock.
        parent = os.path.join(self.job, "20251015", "C400",
                              "B001_ado_6006_20251015")
        fx.make_canon_cinema_card(parent, model="C400", letter="B",
                                  mxf=1, date="240102")
        cards, card = self._single_card("C400")
        self.assertTrue(self._dest(cards, card).startswith("20251015"))

    def test_c50_crm_card(self):
        fx.make_canon_cinema_card(self.job, model="C50", letter="C", crm=2)
        cards, card = self._single_card("C50")
        self.assertEqual(self._dest(cards, card),
                         os.path.join("20261110", "Videos", "C50",
                                      "CanonC_0001"))

    def test_c50_xfvc_card(self):
        # Real layout: Videos/20260930/<interview>/C-C50/C-CAM_C50_C003
        parent = os.path.join(self.job, "20260930", "Jason_Cherok_DSG",
                              "C-C50")
        fx.make_canon_cinema_card(parent, model="C50", letter="C", reel=3,
                                  xfvc=4, date="260930",
                                  folder_name="C-CAM_C50_C003")
        cards, card = self._single_card("C50")
        self.assertEqual(self._dest(cards, card),
                         os.path.join("20260930", "Videos", "C50",
                                      "C-CAM_C50_C003"))

    def test_c50_mixed_formats_card(self):
        fx.make_canon_cinema_card(self.job, model="C50", letter="A",
                                  crm=1, xfvc=1, mxf=1)
        _cards, card = self._single_card("C50")
        self.assertEqual(len(card.clips), 3)


class CanonModelBoundaryTests(unittest.TestCase):
    """A shorter model number must never claim a longer one."""

    def setUp(self):
        self.det = CanonDetector()

    def test_normalize(self):
        cases = {
            "EOS C50": "C50",
            "Canon EOS C50": "C50",
            "EOS C500": "C500",          # not C50
            "EOS C500 Mark II": "C500Mk2",
            "EOS C700": "C700",          # not C70
            "EOS C70": "C70",
            "EOS C80": "C80",
            "EOS R50": "R50",            # not R5
            "EOS R5 C": "R5C",
            "EOS C400": "C400",
        }
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(self.det._normalize_canon_model(raw), want)

    def test_mxf_header_c500_is_not_c50(self):
        root = tempfile.mkdtemp(prefix="ptx_canon_b_")
        try:
            for header, want in (("EOS C500", "C500"), ("EOS C700", "C700"),
                                 ("EOS C50", "C50")):
                with self.subTest(header=header):
                    card = fx.make_canon_mxf_header_card(
                        os.path.join(root, want), header_model=header)
                    res = classify_media_file(_media(card, {".mxf"})[0], {})
                    self.assertEqual(res.camera_label, want)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def _resolve(self, camera_str, existing="Canon_CRM"):
        res = CameraDetectionResult(camera_type="Canon_CRM",
                                    camera_label=existing,
                                    confidence="definitive")
        self.det.add_resolve_evidence(camera_str, "Canon_CRM", res)
        return res.camera_label

    def test_resolve_metadata_refines_c50(self):
        self.assertEqual(self._resolve("Canon EOS C50"), "C50")

    def test_resolve_metadata_c500_not_c50(self):
        # Unmapped C500 falls back to the raw Resolve string — never C50.
        self.assertEqual(self._resolve("Canon EOS C500"), "Canon EOS C500")
        self.assertEqual(self._resolve("Canon EOS C700"), "Canon EOS C700")


if __name__ == "__main__":
    unittest.main()
