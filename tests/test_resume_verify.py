"""
Resume renders and proxy verification.

What has to hold:

  * A proxy only counts as done when it's a FINISHED file of the right
    length: a crashed or stopped render leaves a same-name file that passes a
    name/size check but has no QuickTime index (moov) or MXF footer, or is
    short. Those are "bad", never "ok".
  * Resume: render only clips without a usable proxy. A card stopped at clip
    180 of 205 renders the last 25; its usable proxies are kept.
  * Preflight only reads. It deletes nothing and keeps every card (so a
    re-check after changing destination still lists finished cards).
    Unusable proxies are replaced at render start, card- and stem-scoped.
  * The proxy folder for a resumed subset is decided over the FULL card set,
    so a new card whose names overlap a finished card's keeps its own
    subfolder instead of writing into the shared folder.
  * After the render, every clip's proxy is verified; failures are listed.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
import resolve_proxy_transcode as engine
from proxy_verify import duration_matches, probe_proxy
from resolve_proxy_transcode import (
    derive_proxy_dir,
    prepare_render,
    render_proxies,
    run_preflight_checks,
    scan_input_folder,
)
from tests import fixtures as fx
from tests.test_output_profiles import FakeProject, FakeResolve


def _real(p):
    return os.path.realpath(str(p))


class ProbeTests(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ptx_probe_")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def probe(self, **kw):
        return probe_proxy(fx.write_proxy_file(self.dir, "A001C001", **kw))

    def test_finished_files(self):
        mov = self.probe(duration_sec=64.25)
        self.assertTrue(mov.complete)
        self.assertAlmostEqual(mov.duration_sec, 64.25, places=3)
        self.assertTrue(self.probe(ext=".mp4").complete)
        mxf = self.probe(ext=".mxf")
        self.assertTrue(mxf.complete)
        self.assertIsNone(mxf.duration_sec)

    def test_resized_profile_rejects_source_raster(self):
        from dataclasses import replace

        clip = engine.MediaClip("/missing/source.mxf", "source.mxf", ".mxf",
                                "A001", "Sony", self.dir, width=8640, height=5760)
        profile = replace(engine.default_profile(), resolution="fit_1080p")
        path = Path(fx.write_proxy_file(self.dir, "source", raster=(8640, 5760)))
        self.assertEqual(probe_proxy(path).raster, (8640, 5760))
        self.assertEqual(engine._proxy_problem(path, clip, profile=profile),
                         "is 8640×5760, but the profile calls for 1620×1080")
        path = Path(fx.write_proxy_file(self.dir, "scaled", raster=(1620, 1080)))
        self.assertIsNone(engine._proxy_problem(path, clip, profile=profile))

    def test_emotion_studios_checks_codec_raster_and_exact_channel_count(self):
        from output_profiles import EMOTION_STUDIOS_PROFILE_ID, profile_from_param

        clip = engine.MediaClip("/missing/source_001.R3D", "source.R3D", ".r3d",
                                "A001", "RED", self.dir, width=4096, height=2160,
                                audio_channels=4)
        profile = profile_from_param(EMOTION_STUDIOS_PROFILE_ID)
        self.assertEqual(engine._acceptable_proxy_stems(clip, profile), {"source"})
        cases = [
            (b"hvc1", (4096, 2160), 4, None),
            (b"avc1", (4096, 2160), 4, "QuickTime H.265"),
            (b"hvc1", (1920, 1080), 4, "source is 4096×2160"),
            (b"hvc1", (4096, 2160), 2, "source has 4"),
        ]
        for codec, raster, channels, expected in cases:
            with self.subTest(codec=codec, raster=raster, channels=channels):
                path = Path(fx.write_proxy_file(self.dir, "source", raster=raster,
                                                audio_channels=channels, video_fourcc=codec))
                problem = engine._proxy_problem(path, clip, profile=profile)
                if expected is None:
                    self.assertIsNone(problem)
                else:
                    self.assertIn(expected, problem)

    def test_unfinished_files(self):
        cases = {
            "no_moov": ("movie index", {}),
            "truncated": ("cut short", {}),
            "no_footer": ("footer", {"ext": ".mxf"}),
        }
        for broken, (words, extra) in cases.items():
            with self.subTest(broken=broken):
                pr = self.probe(broken=broken, **extra)
                self.assertFalse(pr.complete)
                self.assertIn(words, pr.problem)

    def test_garbage_and_wrong_types(self):
        path = os.path.join(self.dir, "zeros.mov")
        with open(path, "wb") as f:
            f.write(b"\x00" * 20000)          # size 0 atom = "to end", but no moov
        self.assertFalse(probe_proxy(path).complete)
        path = os.path.join(self.dir, "x.mxf")
        with open(path, "wb") as f:
            f.write(b"\x00" * 20000)
        self.assertIn("isn't an MXF", probe_proxy(path).problem)
        self.assertFalse(probe_proxy(os.path.join(self.dir, "x.avi")).complete)
        self.assertFalse(probe_proxy(os.path.join(self.dir, "missing.mov")).complete)

    def test_mxf_footer_found_without_rip(self):
        path = fx.write_proxy_file(self.dir, "A001C001", ext=".mxf")
        with open(path, "rb") as f:
            data = f.read()
        rip_at = data.rfind(bytes.fromhex("060e2b34020501010d01020101110100"))
        with open(path, "wb") as f:
            f.write(data[:rip_at])          # footer partition kept, RIP dropped
        self.assertTrue(probe_proxy(path).complete)

    def test_duration_tolerance(self):
        self.assertTrue(duration_matches(64.0, 64.08, 25))     # 2 frames off
        self.assertTrue(duration_matches(600.0, 602.0, 25))    # 0.33% of 10 min
        self.assertFalse(duration_matches(30.0, 64.0, 25))     # stopped early
        self.assertFalse(duration_matches(63.0, 64.0, 25))
        self.assertTrue(duration_matches(None, 64.0, 25))      # unknown: no verdict
        self.assertTrue(duration_matches(64.0, None, 25))


class CardCase(unittest.TestCase):
    """A scanned Canon card with source lengths as preflight would set them."""

    clips = 4

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_resume_")
        cam = os.path.join(self.root, "20261110", "Videos", "C400")
        fx.make_canon_cinema_card(cam, model="C400", letter="F", xfvc=self.clips)
        self.cards = scan_input_folder(self.root)
        self.card = self.cards[0]
        for c in self.card.clips:
            c.width, c.height, c.fps, c.audio_channels = 3840, 2160, 25.0, 2
            c.duration_sec = 64.0
        self.pdir = derive_proxy_dir(self.card)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def stem(self, i):
        return Path(self.card.clips[i].filename).stem

    def proxy(self, i, **kw):
        kw.setdefault("duration_sec", 64.0)
        return fx.write_proxy_file(self.pdir, self.stem(i), **kw)

    def detect(self):
        engine._detect_existing_proxies(self.cards, Path(self.root))


class PerClipDetectionTests(CardCase):

    def test_states_and_counts(self):
        self.proxy(0)                                   # good
        self.proxy(1, broken="no_moov")                 # crashed render
        self.proxy(2, duration_sec=21.5)                # stopped early
        self.detect()                                   # clip 3: missing
        states = [c.proxy_state for c in self.card.clips]
        self.assertEqual(states, ["ok", "bad", "bad", "missing"])
        self.assertEqual(self.card.proxy_status, "partial")
        self.assertEqual((self.card.proxied_count, self.card.proxy_bad_count), (1, 2))
        self.assertIn("movie index", self.card.clips[1].proxy_problem)
        self.assertIn("21.5 s long but the source is 64.0 s", self.card.clips[2].proxy_problem)
        self.assertTrue(self.card.clips[2].proxy_problem.startswith(self.stem(2)))

    def test_truncated_last_clip_no_longer_marks_card_complete(self):
        # The hole this closes: a crash on the LAST clip left every stem present.
        for i in range(self.clips - 1):
            self.proxy(i)
        self.proxy(self.clips - 1, broken="truncated")
        self.detect()
        self.assertEqual(self.card.proxy_status, "partial")
        self.assertEqual(self.card.proxied_count, self.clips - 1)

    def test_length_unknown_at_scan_only_checks_container(self):
        for c in self.card.clips:
            c.duration_sec = None
        for i in range(self.clips):
            self.proxy(i, duration_sec=5.0)
        self.detect()
        self.assertEqual(self.card.proxy_status, "complete")

    def test_any_usable_extension_counts(self):
        self.proxy(0, broken="no_moov")
        fx.write_proxy_file(self.pdir, self.stem(0), ext=".mxf")   # other profile, finished
        self.detect()
        self.assertEqual(self.card.clips[0].proxy_state, "ok")


class PreflightReadsOnlyTests(CardCase):

    def test_preflight_deletes_nothing_and_counts_pending(self):
        good = self.proxy(0)
        bad = self.proxy(1, broken="no_moov")
        out = os.path.join(self.root, "out")
        os.makedirs(out)
        pf = run_preflight_checks(self.cards, out, self.root, 0)
        self.assertTrue(os.path.exists(good))
        self.assertTrue(os.path.exists(bad), "preflight deleted a proxy")
        self.assertEqual((pf.clips_to_render, pf.clips_proxied), (3, 1))
        self.assertTrue(any("only the other 3 will render" in w for w in pf.warnings), pf.warnings)
        self.assertTrue(any("unusable and will be replaced" in w for w in pf.warnings), pf.warnings)

    def test_complete_card_stays_in_list_across_rechecks(self):
        for i in range(self.clips):
            self.proxy(i)
        out = os.path.join(self.root, "out")
        os.makedirs(out)
        for _ in range(2):   # e.g. after the user changes destination
            pf = run_preflight_checks(self.cards, out, self.root, 0)
            self.assertEqual(len(self.cards), 1)
            self.assertEqual(len(pf.skipped_cards), 1)
            self.assertEqual(pf.clips_to_render, 0)


class PrepareRenderTests(CardCase):

    def test_resume_renders_only_pending_and_replaces_bad(self):
        good = self.proxy(0)
        bad = self.proxy(1, broken="no_moov")
        plan = prepare_render(self.cards, self.root)
        self.assertEqual(plan.clips_to_render, 3)
        self.assertEqual(plan.clips_already_done, 1)
        self.assertEqual(plan.unusable_removed, 1)
        self.assertTrue(os.path.exists(good), "a usable proxy was deleted")
        self.assertFalse(os.path.exists(bad), "the unusable proxy wasn't replaced")
        rendered = {Path(c.filename).stem for s in plan.specs for c in s.clips}
        self.assertEqual(rendered, {self.stem(i) for i in (1, 2, 3)})
        self.assertTrue(all(_real(s.proxy_dir) == _real(self.pdir) for s in plan.specs))
        self.assertTrue(all(s.proxy_dir_final for s in plan.specs))

    def test_nothing_to_render(self):
        for i in range(self.clips):
            self.proxy(i)
        plan = prepare_render(self.cards, self.root)
        self.assertEqual(plan.specs, [])
        self.assertEqual(plan.cards_complete, 1)

    def test_render_writes_into_the_planned_folder_and_verifies(self):
        self.proxy(0)
        plan = prepare_render(self.cards, self.root)
        proj = FakeProject()
        results = render_proxies(FakeResolve(proj), plan.specs, self.root)
        self.assertEqual(len(results), 1)
        self.assertEqual(_real(results[0].output_dir), _real(self.pdir))
        self.assertEqual(proj.settings["TargetDir"], results[0].output_dir)
        self.assertEqual(results[0].source_clip_count, 3)


class SubfolderAcrossFinishedCardsTests(unittest.TestCase):
    """Day 2 adds an offload whose clip names overlap a finished day-1 card in
    the same camera folder. The new card must keep its own subfolder when it's
    rendered alone, not fall back to the shared folder of the finished card."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_resume_sub_")
        videos = os.path.join(self.root, "Videos", "FX6")
        fx.make_sony_offload(videos, reel="A001", folder_name="A001_day1")
        fx.make_sony_offload(videos, reel="A001", folder_name="A001_day2")
        self.cards = scan_input_folder(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_new_card_keeps_its_own_folder(self):
        done, new = sorted(self.cards, key=lambda c: c.card_folder)
        for clip in done.clips:
            fx.write_proxy_file(derive_proxy_dir(done), Path(clip.filename).stem)
        plan = prepare_render(self.cards, self.root)
        self.assertEqual(len(plan.specs), 1)
        spec = plan.specs[0]
        self.assertEqual(_real(spec.card_folder), _real(new.card_folder))
        self.assertEqual(_real(spec.proxy_dir), _real(derive_proxy_dir(new)))
        self.assertNotEqual(_real(spec.proxy_dir), _real(derive_proxy_dir(done)))
        self.assertTrue(new.proxy_subfolder)
        # render_proxies keeps it rather than re-deciding from this one card.
        results = render_proxies(FakeResolve(FakeProject()), plan.specs, self.root)
        self.assertEqual(_real(results[0].output_dir), _real(derive_proxy_dir(new)))


class PostRenderVerificationTests(CardCase):

    def test_each_clip_checked(self):
        out = Path(self.pdir)
        self.proxy(0)                                   # good
        self.proxy(1, broken="no_moov")                 # unfinished
        self.proxy(2, duration_sec=12.0)                # stopped early
        # clip 3: nothing written
        r = engine.RenderResult(
            timeline_name="C400_F0001", card_id="F0001", camera_label="C400",
            output_dir=str(out), source_clip_count=4,
            _expected_clips=list(self.card.clips),
            _output_extensions=frozenset({".mov"}))
        r = engine._post_render_cleanup(r)
        self.assertEqual(r.output_clip_count, 1)
        self.assertEqual(len(r.failed_clips), 3)
        joined = "\n".join(r.failed_clips)
        self.assertIn("movie index", joined)
        self.assertIn("12.0 s long but the source is 64.0 s", joined)
        self.assertIn(f"{self.card.clips[3].filename} has no proxy", joined)

    def test_only_the_profiles_extension_counts(self):
        fx.write_proxy_file(self.pdir, self.stem(0), ext=".mxf")
        r = engine.RenderResult(
            timeline_name="t", card_id="F0001", camera_label="C400",
            output_dir=self.pdir, source_clip_count=1,
            _expected_clips=[self.card.clips[0]],
            _output_extensions=frozenset({".mov"}))
        self.assertEqual(engine._post_render_cleanup(r).output_clip_count, 0)


if __name__ == "__main__":
    unittest.main()
