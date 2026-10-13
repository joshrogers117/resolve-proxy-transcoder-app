"""
Cardless iPhone/iPad footage — detection + proxy routing.

Phone clips are often AirDropped / Image-Captured straight into a plain folder
with no card structure. The engine must:

  * recognise them from the QuickTime ``moov/meta`` keys the iOS Camera app
    writes (com.apple.quicktime.make=Apple, model=iPhone...), and ONLY from
    that — a plain .MOV with no such keys stays unclaimed (fail-safe);
  * surface one card per folder, labelled by device family ("iPhone"), with no
    needs-review gate (the family IS the routing label);
  * route proxies to ``iPhone_Proxy`` NEXT TO the source folder, whatever the
    folder is called — identically for detection, cleanup and render, in both
    sibling and custom-root modes;
  * keep the collision-aware per-card subfolders when two phone folders would
    write the same proxy filenames into one ``iPhone_Proxy``.

Everything here uses synthetic atom-structured stub files; no real media.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
import resolve_proxy_transcode as engine
from detectors import classify_media_file
from resolve_proxy_transcode import (
    scan_input_folder,
    derive_proxy_dir,
    build_timeline_specs,
    build_reorganize_plan,
)
from tests import fixtures as fx


def _real(path):
    return os.path.normpath(os.path.realpath(path))


class AppleDetectionTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_iphone_det_")
        self.ctx = {}

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _first(self, folder):
        for f in sorted(os.listdir(folder)):
            if f.lower().endswith((".mov", ".mp4")):
                return os.path.join(folder, f)
        raise AssertionError("no movie in fixture")

    def test_iphone_mov_is_apple_iphone(self):
        folder = fx.make_iphone_loose_folder(self.root)
        res = classify_media_file(self._first(folder), self.ctx)
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "Apple")
        self.assertEqual(res.camera_label, "iPhone")
        self.assertEqual(res.confidence, "strong")
        self.assertEqual(res.media_kind, "video")
        self.assertTrue(any("iPhone 15 Pro" in ev.source for ev in res.evidence),
                        "exact model should be preserved in the evidence")

    def test_ipad_model_is_labelled_ipad(self):
        folder = fx.make_iphone_loose_folder(self.root, model="iPad Pro (11-inch)")
        res = classify_media_file(self._first(folder), self.ctx)
        self.assertEqual(res.camera_type, "Apple")
        self.assertEqual(res.camera_label, "iPad")

    def test_apple_unknown_device_gets_generic_apple_label(self):
        folder = fx.make_iphone_loose_folder(self.root, model="MacBookPro18,3")
        res = classify_media_file(self._first(folder), self.ctx)
        self.assertEqual(res.camera_type, "Apple")
        self.assertEqual(res.camera_label, "Apple")

    def test_non_apple_quicktime_keys_yield_nothing(self):
        folder = fx.make_non_apple_quicktime_folder(self.root)
        res = classify_media_file(self._first(folder), self.ctx)
        self.assertIsNone(res, "a non-Apple keys-bearing MOV must stay unclaimed")

    def test_mp4_extension_is_also_detected(self):
        folder = fx.make_iphone_loose_folder(self.root, ext=".mp4")
        res = classify_media_file(self._first(folder), self.ctx)
        self.assertEqual(res.camera_label, "iPhone")

    def test_structural_variants_are_parsed(self):
        variants = {
            "moov_first": dict(moov_first=True),
            "iso_fullbox": dict(iso_fullbox=True),
            "meta_in_udta": dict(meta_in_udta=True),
            "largesize_mdat": dict(largesize_mdat=True),
            "mp42_brand": dict(brand=b"mp42"),
        }
        for name, kw in variants.items():
            with self.subTest(variant=name):
                folder = fx.make_iphone_loose_folder(
                    self.root, folder_name=f"v_{name}", **kw)
                res = classify_media_file(self._first(folder), {})
                self.assertIsNotNone(res, name)
                self.assertEqual(res.camera_label, "iPhone", name)

    def test_truncated_or_garbage_files_never_raise(self):
        folder = os.path.join(self.root, "junk")
        os.makedirs(folder)
        good = fx.make_quicktime_movie_bytes()
        cases = {
            "empty.mov": b"",
            "tiny.mov": b"\x00\x00\x00\x08",
            "truncated.mov": good[: len(good) // 2],
            "garbage.mov": b"\xff" * 4096,
            "bogus_size.mov": b"\x00\x00\x00\x04ftyp" + b"\x00" * 64,
            "only_mdat.mov": good[:8] + b"\x00\x00\x00\x00mdat" + b"\x00" * 512,
        }
        for name, data in cases.items():
            path = os.path.join(folder, name)
            with open(path, "wb") as f:
                f.write(data)
            with self.subTest(file=name):
                self.assertIsNone(classify_media_file(path, {}))

    def test_blackmagic_cam_app_clip_is_iphone(self):
        # Real-drive case: Blackmagic Camera iOS app — no make key, model is
        # "Apple iPhone 18 Pro Max 24mm", software "Blackmagic Cam ...".
        folder = fx.make_blackmagic_cam_app_folder(self.root)
        res = classify_media_file(self._first(folder), self.ctx)
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "Apple")
        self.assertEqual(res.camera_label, "iPhone")
        self.assertEqual(res.confidence, "strong")
        self.assertNotEqual(res.confidence, "conflicting")
        self.assertTrue(any("Blackmagic Cam" in ev.source for ev in res.evidence))

    def test_blackmagic_cam_app_clip_with_marker_in_head_does_not_conflict(self):
        # If the 'blackmagic-design' marker lands in the head (tiny clip or
        # faststart layout), BlackmagicDetector must stand down: a phone clip
        # routes as iPhone footage, never as a Blackmagic camera and never as a
        # needs-review conflict between the two.
        folder = fx.make_blackmagic_cam_app_folder(self.root, folder_name="short",
                                                   marker_in_head=True)
        res = classify_media_file(self._first(folder), self.ctx)
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "Apple")
        self.assertEqual(res.camera_label, "iPhone")
        self.assertEqual(res.confidence, "strong")
        self.assertFalse(any(ev.camera_type == "Blackmagic" for ev in res.evidence))

    def test_real_blackmagic_mov_is_still_blackmagic(self):
        # Guard against the stand-down over-reaching: a genuine Blackmagic
        # camera MOV (marker, no Apple keys) is still Blackmagic.
        card = fx.make_blackmagic_mov_card(self.root)
        path = self._first(card)
        res = classify_media_file(path, self.ctx)
        self.assertIsNotNone(res)
        self.assertEqual(res.camera_type, "Blackmagic")

    def test_plain_mov_without_keys_stays_unclaimed(self):
        folder = os.path.join(self.root, "plain")
        os.makedirs(folder)
        path = os.path.join(folder, "clip.mov")
        with open(path, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypqt  " + b"\x00" * 8192)
        self.assertIsNone(classify_media_file(path, {}))


class IphoneScanAndRoutingTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_iphone_scan_")
        self.custom = tempfile.mkdtemp(prefix="ptx_iphone_out_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.custom, ignore_errors=True)

    def test_loose_folder_scans_as_one_iphone_card(self):
        folder = fx.make_iphone_loose_folder(self.root, folder_name="Phone Clips")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card.camera_type, "Apple")
        self.assertEqual(card.camera_label, "iPhone")
        self.assertEqual(_real(card.card_folder), _real(folder))
        self.assertEqual(len(card.clips), 2)
        self.assertEqual(card.card_id, "PHONECLIPS")
        self.assertFalse(card.needs_review, card.review_reason)
        self.assertEqual(card.proxy_status, "none")

    def test_generic_apple_device_is_routed_to_review(self):
        fx.make_iphone_loose_folder(self.root, folder_name="Mac Capture",
                                    model="MacBookPro18,3")
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 1)
        self.assertTrue(cards[0].needs_review)
        self.assertIn("generic:Apple", cards[0].review_reason)

    def test_proxies_go_to_iphone_proxy_next_to_source_folder(self):
        folder = fx.make_iphone_loose_folder(self.root, folder_name="josh iphone")
        cards = scan_input_folder(self.root)
        card = cards[0]
        expected = os.path.join(os.path.dirname(folder), "iPhone_Proxy")
        self.assertEqual(_real(derive_proxy_dir(card)), _real(expected))
        self.assertEqual(_real(derive_proxy_dir(card, "sibling", "")), _real(expected))

    def test_custom_root_uses_iphone_proxy_under_base(self):
        fx.make_iphone_loose_folder(self.root, folder_name="Phone Clips")
        card = scan_input_folder(self.root)[0]
        self.assertEqual(_real(derive_proxy_dir(card, "custom_root", self.custom)),
                         _real(os.path.join(self.custom, "iPhone_Proxy")))

    def test_nested_phone_folder_does_not_walk_up_to_videos(self):
        # Even when nested under a conventional Videos/ tree, the proxy folder
        # is `iPhone_Proxy` beside the SOURCE folder — not `Videos/<x>_Proxy`.
        videos = os.path.join(self.root, "20261012", "Videos", "iPhone")
        os.makedirs(videos)
        folder = fx.make_iphone_loose_folder(videos, folder_name="Day1")
        card = scan_input_folder(self.root)[0]
        self.assertEqual(_real(derive_proxy_dir(card)),
                         _real(os.path.join(videos, "iPhone_Proxy")))
        self.assertEqual(_real(card.card_folder), _real(folder))

    def test_existing_iphone_proxies_mark_card_complete(self):
        folder = fx.make_iphone_loose_folder(self.root, folder_name="Phone Clips",
                                             stems=("IMG_0001", "IMG_0002"))
        proxy_dir = os.path.join(os.path.dirname(folder), "iPhone_Proxy")
        fx.write_proxy_file(proxy_dir, "IMG_0001")
        fx.write_proxy_file(proxy_dir, "IMG_0002")
        card = scan_input_folder(self.root)[0]
        self.assertEqual(card.proxy_status, "complete")
        self.assertEqual(_real(card.proxy_folder), _real(proxy_dir))

    def test_render_dir_matches_detection_dir(self):
        fx.make_iphone_loose_folder(self.root, folder_name="Phone Clips")
        for mode, base in (("sibling", ""), ("custom_root", self.custom)):
            with self.subTest(mode=mode):
                cards = scan_input_folder(self.root)
                card = cards[0]
                specs = build_timeline_specs(cards, mode, base)
                engine._finalize_spec_proxy_dirs(specs, mode, base)
                render_dir = next(s.proxy_dir for s in specs
                                  if s.card_id == card.card_id)
                self.assertEqual(_real(render_dir),
                                 _real(derive_proxy_dir(card, mode, base)))
                self.assertEqual(Path(render_dir).name, "iPhone_Proxy")

    def test_two_phone_folders_with_same_filenames_get_distinct_subfolders(self):
        fx.make_iphone_loose_folder(self.root, folder_name="PhoneA",
                                    stems=("IMG_0001", "IMG_0002"))
        fx.make_iphone_loose_folder(self.root, folder_name="PhoneB",
                                    stems=("IMG_0001", "IMG_0003"))
        cards = scan_input_folder(self.root)
        self.assertEqual(len(cards), 2)
        dirs = {c.card_id: _real(derive_proxy_dir(c)) for c in cards}
        self.assertEqual(len(set(dirs.values())), 2, dirs)
        shared_base = _real(os.path.join(self.root, "iPhone_Proxy"))
        for d in dirs.values():
            self.assertEqual(_real(os.path.dirname(d)), shared_base)
            self.assertNotEqual(d, shared_base)

    def test_two_phone_folders_with_disjoint_filenames_share_flat_folder(self):
        fx.make_iphone_loose_folder(self.root, folder_name="PhoneA",
                                    stems=("IMG_0001", "IMG_0002"))
        fx.make_iphone_loose_folder(self.root, folder_name="PhoneB",
                                    stems=("IMG_0101", "IMG_0102"))
        cards = scan_input_folder(self.root)
        dirs = {_real(derive_proxy_dir(c)) for c in cards}
        self.assertEqual(dirs, {_real(os.path.join(self.root, "iPhone_Proxy"))})

    def test_reorganize_routes_phone_folder_under_videos_iphone(self):
        folder = fx.make_iphone_loose_folder(self.root, folder_name="Phone Clips")
        cards = scan_input_folder(self.root)
        plan = build_reorganize_plan(self.root, cards, job_name="ado_1234_test")
        self.assertEqual(plan.needs_review, [])
        video_moves = [m for m in plan.moves if m.media_type == "video"]
        self.assertEqual(len(video_moves), 1)
        mv = video_moves[0]
        self.assertEqual(_real(mv.source), _real(folder))
        parts = Path(mv.destination).parts
        self.assertIn("Videos", parts)
        self.assertEqual(parts[parts.index("Videos") + 1], "iPhone")
        self.assertEqual(Path(mv.destination).name, "Phone Clips")
        self.assertFalse(any(_real(b["source"]) == _real(folder) for b in plan.blocked))

    def test_blackmagic_cam_app_folder_named_iphone_routes_to_iphone_proxy(self):
        # Drive layout seen in production: {date}/iPhone/B001_..._C146.mov
        day = os.path.join(self.root, "20261013")
        folder = fx.make_blackmagic_cam_app_folder(
            day, folder_name="iPhone",
            stems=("B001_10121453_C146", "B001_10121454_C147", "B997_08100956_C082"))
        cards = scan_input_folder(day)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card.camera_label, "iPhone")
        self.assertEqual(len(card.clips), 3)
        self.assertFalse(card.needs_review, card.review_reason)
        self.assertEqual(_real(card.card_folder), _real(folder))
        self.assertEqual(_real(derive_proxy_dir(card)),
                         _real(os.path.join(day, "iPhone_Proxy")))

    def test_other_cards_are_unaffected(self):
        # A regular camera card next to a phone folder keeps its own
        # `{camera}_Proxy` routing; the override is Apple-only.
        fx.make_iphone_loose_folder(self.root, folder_name="Phone Clips")
        videos = os.path.join(self.root, "Videos", "FX6")
        os.makedirs(videos)
        fx.make_sony_offload(videos, reel="A001", model="ILME-FX6",
                             folder_name="A001_day1")
        cards = scan_input_folder(self.root)
        by_label = {c.camera_label: c for c in cards}
        self.assertIn("iPhone", by_label)
        sony = next(c for c in cards if c.camera_type == "Sony")
        self.assertEqual(Path(derive_proxy_dir(sony)).name, "FX6_Proxy")
        self.assertEqual(Path(derive_proxy_dir(by_label["iPhone"])).name, "iPhone_Proxy")


if __name__ == "__main__":
    unittest.main()
