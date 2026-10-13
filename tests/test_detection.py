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

    def test_canon_mp4_in_xfvc_is_r5mk2(self):
        # R5 Mark II XF-AVC reel: XFVC/ path is definitive Canon, header
        # token "Canon EOS R5m2" refines the model.
        card = fx.make_canon_xfvc_card(self.root)
        res = self._classify(_first_media(card, {".mp4"}))
        self.assertEqual(res.camera_type, "Canon_MP4")
        self.assertEqual(res.confidence, "definitive")
        self.assertEqual(res.camera_label, "R5Mk2")

    def test_canon_xfvc_flattened_cpf_sidecar_is_canon_mp4(self):
        # XFVC wrapper stripped by the DIT — the _CANON clip name + CPF
        # sidecar together are still strong Canon evidence.
        card = fx.make_canon_xfvc_card(self.root, flattened=True)
        res = self._classify(_first_media(card, {".mp4"}))
        self.assertEqual(res.camera_type, "Canon_MP4")
        self.assertEqual(res.camera_label, "R5Mk2")

    def test_bare_mp4_without_evidence_stays_unclaimed(self):
        # A lone .mp4 with no XFVC path, no CPF sidecar, no _CANON name and
        # no recognizable structure must NOT be claimed as Canon.
        loose = os.path.join(self.root, "loose")
        os.makedirs(loose)
        p = os.path.join(loose, "clip_0001.mp4")
        with open(p, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096)
        self.assertIsNone(classify_media_file(p, self.ctx))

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


# ===========================================================================
# Phase 5C — long-tail model-resolution regressions (detector-level)
# ===========================================================================

class Phase5CModelResolutionTests(unittest.TestCase):
    """Lock in the Phase 5C detector model-resolution fixes so they can't
    silently regress (findings #26 #27 #51 #52 #61)."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_5c_")
        self.ctx = {}

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _classify(self, path):
        res = classify_media_file(path, self.ctx)
        self.assertIsNotNone(res, f"expected a detection result for {path}")
        return res

    # --- #26: RED Komodo-X serial vs Komodo 6K ---

    def test_red_komodox_serial_resolves_komodo_x(self):
        # KXBK serial → Komodo-X, even though the header keyword is "KOMODO 6K".
        card = fx.make_red_komodox_card(self.root, reel="A001")
        res = self._classify(_first_media(card, {".r3d"}))
        self.assertEqual(res.camera_type, "RED")
        self.assertEqual(res.camera_label, "Komodo-X")

    def test_red_kmdbk_serial_resolves_komodo_6k(self):
        # A normal KMDBK serial → Komodo 6K (the non-X body).
        card = fx.make_red_card(self.root, reel="A002",
                                model_text=b"KOMODO 6K", serial=b"KMDBK022540")
        res = self._classify(_first_media(card, {".r3d"}))
        self.assertEqual(res.camera_type, "RED")
        self.assertEqual(res.camera_label, "Komodo 6K")

    # --- #27: Canon "EOS R5 C" spelling variants → R5C (not R5) ---

    def test_canon_r5c_double_space_header(self):
        card = fx.make_canon_mxf_header_card(self.root, header_model="EOS R5  C")
        res = self._classify(_first_media(card, {".mxf"}))
        self.assertEqual(res.camera_type, "Canon_MXF")
        self.assertEqual(res.camera_label, "R5C",
                         "double-space 'EOS R5  C' must resolve to R5C, not R5")

    def test_canon_r5c_hyphen_header(self):
        card = fx.make_canon_mxf_header_card(self.root, header_model="EOS R5-C")
        res = self._classify(_first_media(card, {".mxf"}))
        self.assertEqual(res.camera_type, "Canon_MXF")
        self.assertEqual(res.camera_label, "R5C",
                         "hyphen 'EOS R5-C' must resolve to R5C, not R5")

    def test_canon_plain_r5_header_stays_r5(self):
        # The fix must NOT over-collapse a genuine R5 onto R5C.
        card = fx.make_canon_mxf_header_card(self.root, header_model="EOS R5")
        res = self._classify(_first_media(card, {".mxf"}))
        self.assertEqual(res.camera_type, "Canon_MXF")
        self.assertEqual(res.camera_label, "R5")

    # --- #51: BRAW model name stored as UTF-16 ---

    def test_braw_utf16_model_is_resolved(self):
        card = fx.make_braw_card_utf16_model(self.root, model="URSA Cine 12K LF")
        res = self._classify(_first_media(card, {".braw"}))
        self.assertEqual(res.camera_type, "Blackmagic")
        self.assertEqual(res.camera_label, "URSA Cine 12K LF",
                         "UTF-16 BRAW model name was not decoded (was generic "
                         "Blackmagic) — finding #51")

    # --- #52: blackmagic-design marker straddling the 128 KB head/tail seam ---

    def test_blackmagic_mov_marker_straddling_seam_is_detected(self):
        card = fx.make_blackmagic_mov_seam_card(self.root, model=b"URSA Mini Pro")
        res = self._classify(_first_media(card, {".mov"}))
        self.assertEqual(res.camera_type, "Blackmagic",
                         "a blackmagic-design marker split across the 128 KB "
                         "head/tail seam was missed — finding #52")

    def test_blackmagic_mov_marker_straddling_seam_resolves_model(self):
        # The model keyword (just past the marker, in the tail) resolves too.
        card = fx.make_blackmagic_mov_seam_card(self.root, model=b"URSA Mini Pro")
        res = self._classify(_first_media(card, {".mov"}))
        self.assertEqual(res.camera_type, "Blackmagic")
        self.assertEqual(res.camera_label, "URSA Mini Pro")

    # --- #61: RED DSMC3 platform tag must not shadow a concrete model ---

    def test_red_dsmc3_with_concrete_model_resolves_concrete(self):
        # DSMC3 (shared body platform tag) + KOMODO → concrete model, not DSMC3.
        card = fx.make_red_dsmc3_card(self.root, reel="A001", concrete=b"KOMODO")
        res = self._classify(_first_media(card, {".r3d"}))
        self.assertEqual(res.camera_type, "RED")
        self.assertEqual(res.camera_label, "Komodo 6K",
                         "DSMC3 platform tag shadowed the concrete model "
                         "(finding #61)")

    def test_red_dsmc3_with_raven_resolves_raven(self):
        card = fx.make_red_dsmc3_card(self.root, reel="A002", concrete=b"RAVEN")
        res = self._classify(_first_media(card, {".r3d"}))
        self.assertEqual(res.camera_type, "RED")
        self.assertEqual(res.camera_label, "Raven")
        self.assertNotEqual(res.camera_label, "DSMC3")


if __name__ == "__main__":
    unittest.main()
