"""
Characterization tests for classify_media_file().

These LOCK IN the correct detection behavior of the current engine. They are
expected to PASS against the present code and act as regression guards while
the Phase 0+ safety fixes land in detectors.py / resolve_proxy_transcode.py.

They assert the ECOSYSTEM/type (and, where the signal is definitive, the
model family) — never a brittle exact model string the detector might refine.
"""

import os
import shutil
import tempfile
import unittest

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
from detectors import classify_media_file
from tests import fixtures as fx


def _first_media(card, exts):
    """Return the first file under ``card`` whose extension is in ``exts``."""
    for root, _dirs, files in os.walk(card):
        for f in sorted(files):
            if os.path.splitext(f)[1].lower() in exts:
                return os.path.join(root, f)
    raise AssertionError(f"no {exts} file under {card}")


class DetectionCharacterizationTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_det_")
        # Fresh detector cache per test — mirror how a single scan uses one ctx.
        self.ctx = {}

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _classify(self, path):
        res = classify_media_file(path, self.ctx)
        self.assertIsNotNone(res, f"expected a detection result for {path}")
        return res

    # --- definitive-extension detectors ---

    def test_r3d_is_red(self):
        card = fx.make_red_card(self.root)
        res = self._classify(_first_media(card, {".r3d"}))
        self.assertEqual(res.camera_type, "RED")
        self.assertEqual(res.confidence, "definitive")

    def test_braw_is_blackmagic(self):
        card = fx.make_braw_card(self.root)
        res = self._classify(_first_media(card, {".braw"}))
        self.assertEqual(res.camera_type, "Blackmagic")
        self.assertEqual(res.confidence, "definitive")

    def test_ari_is_arri(self):
        card = fx.make_ari_card(self.root)
        res = self._classify(_first_media(card, {".ari"}))
        self.assertEqual(res.camera_type, "ARRI")
        self.assertEqual(res.confidence, "definitive")

    def test_crm_is_canon_ecosystem(self):
        card = fx.make_canon_crm_card(self.root, model="C400")
        res = self._classify(_first_media(card, {".crm"}))
        self.assertEqual(res.camera_type, "Canon_CRM")
        self.assertEqual(res.confidence, "definitive")
        # CRM header carries the model — definitive signal, safe to assert.
        self.assertEqual(res.camera_label, "C400")

    # --- path-structure detectors ---

    def test_canon_mxf_under_contents_clips_is_canon(self):
        card = fx.make_canon_mxf_card(self.root, with_xml=False)
        res = self._classify(_first_media(card, {".mxf"}))
        self.assertEqual(res.camera_type, "Canon_MXF")
        self.assertEqual(res.confidence, "definitive")

    def test_canon_mxf_xml_sidecar_gives_model(self):
        card = fx.make_canon_mxf_card(self.root, model="C300 Mark III",
                                      with_xml=True)
        res = self._classify(_first_media(card, {".mxf"}))
        self.assertEqual(res.camera_type, "Canon_MXF")
        self.assertEqual(res.camera_label, "C300Mk3")

    def test_canon_mp4_in_dcim_is_canon_mp4(self):
        card = fx.make_canon_mp4_dcim_card(self.root)
        res = self._classify(_first_media(card, {".mp4"}))
        self.assertEqual(res.camera_type, "Canon_MP4")

    def test_sony_m4root_is_sony(self):
        card = fx.make_sony_m4root_card(self.root, model="ILME-FX3")
        res = self._classify(_first_media(card, {".mp4"}))
        self.assertEqual(res.camera_type, "Sony")
        self.assertEqual(res.confidence, "definitive")

    def test_sony_clip_xml_sidecar_is_sony(self):
        # Standalone clip-XML path (M4ROOT stripped).
        card = fx.make_sony_clipxml_card(self.root, model="ILME-FX30")
        res = self._classify(_first_media(card, {".mp4"}))
        self.assertEqual(res.camera_type, "Sony")

    # --- naming + sidecar (ARRI) ---

    def test_arri_mxf_with_ale_is_arri(self):
        card = fx.make_arri_ale_card(self.root, model="ALEXA Mini LF")
        res = self._classify(_first_media(card, {".mxf"}))
        self.assertEqual(res.camera_type, "ARRI")
        self.assertEqual(res.confidence, "definitive")

    # --- photo ---

    def test_cr2_in_dcim_is_photo(self):
        card = fx.make_photo_card(self.root, ext=".cr2")
        res = self._classify(_first_media(card, {".cr2"}))
        self.assertEqual(res.camera_type, "Photo")
        self.assertEqual(res.media_kind, "photo")

    def test_arw_in_dcim_is_photo(self):
        card = fx.make_photo_card(self.root, ext=".arw")
        res = self._classify(_first_media(card, {".arw"}))
        self.assertEqual(res.camera_type, "Photo")
        self.assertEqual(res.media_kind, "photo")

    # --- blackmagic mov ---

    def test_blackmagic_mov_marker_is_blackmagic(self):
        card = fx.make_blackmagic_mov_card(self.root)
        res = self._classify(_first_media(card, {".mov"}))
        self.assertEqual(res.camera_type, "Blackmagic")

    # --- non-media is not misclassified ---

    def test_plain_mov_without_signal_is_not_camera_media(self):
        # A bare .mov with no cinema name, no ALE, no BMD marker should not be
        # confidently grabbed by any detector.
        path = os.path.join(self.root, "random_export.mov")
        with open(path, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypqt  " + b"\x00" * 1024)
        res = classify_media_file(path, self.ctx)
        self.assertIsNone(res)


if __name__ == "__main__":
    unittest.main()
