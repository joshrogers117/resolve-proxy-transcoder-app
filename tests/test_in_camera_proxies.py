"""
In-camera proxies are never treated as camera originals.

Bodies that record a proxy alongside the original (Canon C400/C80/C50 to the
proxy SD card as `<clip>_CANON_Proxy.MP4`, Sony XAVC to `M4ROOT/SUB/`, a
`Proxy/` folder beside BRAW originals) stamp the proxy with the same make and
model, so the detectors would claim it as a second set of originals and the
app would transcode it. Real case (MAX job, 2026-11-10): the DIT offloaded each
C400/C50 proxy card into a flattened `CanonF_0001_InCamProxy` beside the card,
and the scan reported 7 cards / 734 clips instead of 4 / 369.

The scan skips them (and reports the skip); the reorg moves a card's proxy
folder along with the card, and never flags it as unclassified media.
"""

import os
import shutil
import tempfile
import time
import unittest

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
from detectors import in_camera_proxy_reason, in_camera_proxy_source_stem
from resolve_proxy_transcode import (
    build_reorganize_plan,
    get_scan_in_camera_proxies,
    scan_input_folder,
)
from tests import fixtures as fx


class InCameraProxyPredicateTests(unittest.TestCase):

    def test_proxies_recognized(self):
        cases = [
            "/V/C400/CanonF_0001_InCamProxy/F_0001C001H261110_0458483V_CANON_Proxy.MP4",
            # unflattened proxy SD card, case-insensitive suffix
            "/V/SD/XFVC/REEL_0001/F_0001C001H261110_0458483V_CANON_proxy.mp4",
            "/V/A001/M4ROOT/SUB/C0001S03.MP4",
            "/V/A001/XDROOT/Sub/C0001S01.MXF",
            "/V/A001/Proxy/A001_08251530_C001.mov",
            "/V/A001/Proxies/A001_08251530_C001.mov",
            "/V/B-cam in-camera proxies/C0001.MP4",
            "/V/CanonF_0001_InCamProxy/F_0001C001H261110_0458483V_CANON.MP4",
        ]
        for path in cases:
            with self.subTest(path=path):
                self.assertIsNotNone(in_camera_proxy_reason(path))

    def test_originals_not_proxies(self):
        cases = [
            "/V/C400/CanonF_0001/XFVC/REEL_0001/F_0001C001H261110_0458483V_CANON.MP4",
            "/V/A001/M4ROOT/CLIP/C0001.MP4",
            "/V/A001/A001_08251530_C001.braw",
            "/V/NoProxy/C0001.MP4",          # no word boundary before "Proxy"
            "/V/Proxy Day/A001/C0001.MP4",   # proxy word not at the end
            "/V/ado_6200_proxy-test/A001/C0001.MP4",
        ]
        for path in cases:
            with self.subTest(path=path):
                self.assertIsNone(in_camera_proxy_reason(path))

    def test_source_stem(self):
        self.assertEqual(
            in_camera_proxy_source_stem("/x/F_0001C001H261110_0458483V_CANON_Proxy.MP4"),
            "F_0001C001H261110_0458483V_CANON")
        self.assertEqual(
            in_camera_proxy_source_stem("/x/A/M4ROOT/SUB/C0001S03.MP4"), "C0001")
        self.assertEqual(
            in_camera_proxy_source_stem("/x/A/Proxy/A001_C001.mov"), "A001_C001")


class InCameraProxyScanTests(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_incam_")
        self.job = os.path.join(self.root, "ado_6119_max-prod")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_flattened_incamproxy_sibling_is_skipped(self):
        # Real MAX layout: Videos/C400/CanonF_0001 + CanonF_0001_InCamProxy.
        cam = os.path.join(self.job, "20261110", "Videos", "C400")
        card = fx.make_canon_cinema_card(cam, model="C400", letter="F",
                                         xfvc=3)
        pf = fx.make_canon_in_camera_proxies(card, model="C400")
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 1, [c.card_folder for c in cards])
        self.assertEqual(cards[0].camera_label, "C400")
        self.assertEqual(len(cards[0].clips), 3)
        self.assertFalse(any("_Proxy" in c.filename for c in cards[0].clips))
        skipped = get_scan_in_camera_proxies()
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["folder"], pf)
        self.assertEqual(skipped[0]["count"], 3)

    def test_proxies_inside_card_tree_are_skipped(self):
        # Proxy card offloaded with its structure into the card folder.
        card = fx.make_canon_cinema_card(self.job, model="C50", letter="G",
                                         crm=2)
        fx.make_canon_in_camera_proxies(
            card, model="C50",
            dest=os.path.join(card, "XFVC", "REEL_0001"))
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(cards[0].clips), 2)
        self.assertEqual({c.extension for c in cards[0].clips}, {".crm"})

    def test_sony_sub_proxies_are_skipped(self):
        card = fx.make_sony_m4root_card(self.job, folder_name="A001_FX6",
                                        model="ILME-FX6")
        fx.add_sony_sub_proxies(card)
        cards = scan_input_folder(self.job)
        clips = [c for cd in cards for c in cd.clips]
        self.assertEqual(len(clips), 1, [c.path for c in clips])
        self.assertIn(os.sep + "CLIP" + os.sep, clips[0].path)

    def test_only_proxies_means_no_cards(self):
        card = fx.make_canon_cinema_card(self.root, model="C400", letter="F",
                                         xfvc=2)
        fx.make_canon_in_camera_proxies(
            card, dest=os.path.join(self.job, "CanonF_0001_InCamProxy"))
        self.assertEqual(scan_input_folder(self.job), [])
        self.assertEqual(get_scan_in_camera_proxies()[0]["count"], 2)


class InCameraProxyReorgTests(unittest.TestCase):
    """The proxy folder travels with its card and is never 'unclassified'."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_incam_reorg_")
        self.job = os.path.join(self.root, "ado_6119_max-prod")
        self.offload = os.path.join(self.job, "C400_offload")
        os.makedirs(self.offload)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _plan(self):
        # XFVC names don't carry a date the engine parses, so the card dates
        # from clip mtime: pin it so the expected 20261110 folder doesn't
        # depend on the day the suite runs.
        pinned = time.mktime((2026, 11, 10, 12, 0, 0, 0, 0, -1))
        for dirpath, _dirs, files in os.walk(self.job):
            for name in files:
                os.utime(os.path.join(dirpath, name), (pinned, pinned))
        cards = scan_input_folder(self.job)
        return build_reorganize_plan(self.job, cards).to_dict()

    def _dest_of(self, plan, source):
        src = os.path.realpath(source)
        hits = [m["destination"] for m in plan["moves"]
                if os.path.realpath(m["source"]) == src]
        self.assertEqual(len(hits), 1, plan["moves"])
        return os.path.relpath(hits[0], plan["root_path"])

    def test_incamproxy_folder_moves_with_card(self):
        card = fx.make_canon_cinema_card(self.offload, model="C400",
                                         letter="F", xfvc=3)
        pf = fx.make_canon_in_camera_proxies(card)
        plan = self._plan()
        self.assertFalse(plan["blocked"], plan["blocked"])
        cam = os.path.join("20261110", "Videos", "C400")
        self.assertEqual(self._dest_of(plan, card),
                         os.path.join(cam, "CanonF_0001"))
        self.assertEqual(self._dest_of(plan, pf),
                         os.path.join(cam, "CanonF_0001_InCamProxy"))

    def test_generic_proxy_folder_gets_card_name(self):
        card = fx.make_canon_cinema_card(self.offload, model="C50",
                                         letter="H", xfvc=2)
        pf = fx.make_canon_in_camera_proxies(
            card, model="C50", dest=os.path.join(self.offload, "Proxy"))
        plan = self._plan()
        self.assertFalse(plan["blocked"], plan["blocked"])
        self.assertEqual(self._dest_of(plan, pf),
                         os.path.join("20261110", "Videos", "C50",
                                      "CanonH_0001_InCamProxy"))

    def test_other_cards_proxies_stay_put(self):
        # A proxy folder whose clips belong to NO card beside it is left alone
        # — not moved with the wrong card, not blocked as unclassified.
        card = fx.make_canon_cinema_card(self.offload, model="C400",
                                         letter="F", xfvc=2)
        elsewhere = fx.make_canon_cinema_card(self.root, model="C400",
                                              letter="G", xfvc=2)
        pf = fx.make_canon_in_camera_proxies(
            elsewhere, dest=os.path.join(self.offload, "CanonG_0001_InCamProxy"))
        plan = self._plan()
        self.assertFalse(plan["blocked"], plan["blocked"])
        self.assertNotIn(os.path.realpath(pf),
                         {os.path.realpath(m["source"]) for m in plan["moves"]})
        self._dest_of(plan, card)

    def test_partial_proxy_set_still_moves(self):
        # Proxies for only some clips (proxy recording toggled mid-day).
        card = fx.make_canon_cinema_card(self.offload, model="C400",
                                         letter="F", xfvc=3)
        first = sorted(os.listdir(os.path.join(card, "XFVC", "REEL_0001")))[0]
        pf = fx.make_canon_in_camera_proxies(
            card, only_stems={os.path.splitext(first)[0]})
        plan = self._plan()
        self.assertTrue(self._dest_of(plan, pf).endswith("CanonF_0001_InCamProxy"))

    def test_proxy_folder_with_audio_is_not_a_companion(self):
        card = fx.make_canon_cinema_card(self.offload, model="C400",
                                         letter="F", xfvc=2)
        pf = fx.make_canon_in_camera_proxies(card)
        with open(os.path.join(pf, "scratch.wav"), "wb") as fh:
            fh.write(b"RIFF" + b"\x00" * 64)
        plan = self._plan()
        self.assertNotIn(os.path.realpath(pf),
                         {os.path.realpath(m["source"]) for m in plan["moves"]})
        # …and the stray WAV can't drag the proxy video into Audio/.
        rp = os.path.realpath(pf)
        for m in plan["moves"]:
            src = os.path.realpath(m["source"])
            if m["media_type"] == "audio":
                self.assertFalse(rp == src or rp.startswith(src + os.sep), m)


if __name__ == "__main__":
    unittest.main()
