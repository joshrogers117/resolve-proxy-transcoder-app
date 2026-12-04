"""
Output profiles: configurable render format, codec, bitrate and size.

The render settings used to be hard-coded (QuickTime / H.264, AAC, auto
bitrate ladder). They now come from a profile. What has to hold:

  * The default profile reproduces the original settings exactly.
  * Profiles are untrusted data (Swift app, a JSON file): only containers that
    write one source-named file per clip are accepted.
  * Format/codec ids are matched against what THIS Resolve reports, tolerantly
    (id or description); a codec it lacks is an error before anything renders,
    and a job whose format/codec Resolve didn't take is never queued.
  * Fixed-rate codecs (ProRes/DNx) never get a bitrate; UseUniqueFilenames is
    always False; frame rate and aspect always follow the source.
  * Existing-proxy detection accepts every proxy extension, and post-render
    verification counts only the profile's own.

No real Resolve: a fake project records what the engine asks of it.
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
import output_profiles as op
import resolve_proxy_transcode as engine
from resolve_proxy_transcode import (
    build_timeline_specs,
    derive_proxy_dir,
    render_proxies,
    scan_input_folder,
)
from tests import fixtures as fx


# Shaped like Resolve's GetRenderFormats() / GetRenderCodecs(): {label: id}.
FORMATS = {
    "QuickTime": "mov", "MP4": "mp4", "MXF OP1A": "mxf_op1a",
    "MXF OP-Atom": "mxf", "EXR": "exr", "DPX": "dpx",
}
CODECS = {
    "mov": {"H.264": "H264", "H.265": "H265",
            "Apple ProRes 422 Proxy": "ProRes422P",
            "Apple ProRes 422 LT": "ProRes422LT",
            "DNxHR LB": "DNxHRLB"},
    "mp4": {"H.264": "H264", "H.265": "H265"},
    "mxf_op1a": {"DNxHR LB": "DNxHRLB"},
    "mxf": {"DNxHR LB": "DNxHRLB"},
}


class FakeProject:
    """Records render calls; behaves like a Resolve project for render_proxies."""

    def __init__(self, formats=FORMATS, codecs=CODECS, accept_codec=True,
                 refuse_keys=()):
        self.formats = formats
        self.codecs = codecs
        self.accept_codec = accept_codec
        self.refuse_keys = set(refuse_keys)
        self.current = {"format": "mov", "codec": "H264"}
        self.settings_calls = []
        self.jobs = 0
        self.preset = None

    # render format queries
    def GetRenderFormats(self):
        return dict(self.formats)

    def GetRenderCodecs(self, fmt):
        return dict(self.codecs.get(fmt, {}))

    def SetCurrentRenderFormatAndCodec(self, fmt, codec):
        if self.accept_codec:
            self.current = {"format": fmt, "codec": codec}
        return self.accept_codec

    def GetCurrentRenderFormatAndCodec(self):
        return dict(self.current)

    def SetRenderSettings(self, settings):
        self.settings_calls.append(dict(settings))
        return not (set(settings) & self.refuse_keys)

    @property
    def settings(self):
        merged = {}
        for call in self.settings_calls:
            merged.update(call)
        return merged

    # render_proxies plumbing
    def GetRenderPresetList(self):
        return ["Premiere XML", "YouTube"]

    def LoadRenderPreset(self, name):
        self.preset = name
        return True

    def SetCurrentRenderMode(self, mode):
        return True

    def SetCurrentTimeline(self, tl):
        return True

    def AddRenderJob(self):
        self.jobs += 1
        return f"job{self.jobs}"

    def GetMediaPool(self):
        return FakePool()


class FakePool:
    def GetRootFolder(self):
        return SimpleNamespace(GetSubFolderList=lambda: [], GetName=lambda: "root")

    def AddSubFolder(self, root, name):
        return SimpleNamespace(GetName=lambda: name)

    def SetCurrentFolder(self, folder):
        return True

    def ImportMedia(self, paths):
        return [SimpleNamespace(path=p) for p in paths]

    def CreateTimelineFromClips(self, name, items):
        return SimpleNamespace(SetSetting=lambda k, v: True,
                               GetStartFrame=lambda: 0, GetEndFrame=lambda: 100)


class FakeResolve:
    def __init__(self, project):
        self.project = project
        self.created = []
        self.deleted = []
        pm = SimpleNamespace(
            GetCurrentProject=lambda: self.project,
            CreateProject=self._create,
            CloseProject=lambda p: True,
            DeleteProject=lambda name: self.deleted.append(name) or True,
            SaveProject=lambda: True,
        )
        self.GetProjectManager = lambda: pm

    def _create(self, name):
        self.created.append(name)
        return self.project


def profile(**kw):
    base = dict(name="Test", format="mov", codec="H264", codec_label="H.264")
    base.update(kw)
    return op.normalize_profile(base)


def resolved(p, formats=FORMATS, codecs=CODECS):
    return op.resolve_against(p, formats, lambda f: codecs.get(f, {}))


class DefaultProfileTests(unittest.TestCase):
    """The default must render exactly what the app always rendered."""

    def test_default_reproduces_original_settings(self):
        proj = FakeProject()
        r = resolved(op.default_profile())
        err, warns = op.apply_to_project(proj, r, width=3840, height=2160,
                                         fps=23.976, target_dir="/out/C400_Proxy")
        self.assertIsNone(err)
        self.assertEqual(warns, [])
        self.assertEqual(proj.current, {"format": "mov", "codec": "H264"})
        s = proj.settings
        self.assertEqual(s["TargetDir"], "/out/C400_Proxy")
        self.assertEqual((s["FormatWidth"], s["FormatHeight"]), (3840, 2160))
        self.assertEqual(s["FrameRate"], 23.976)
        self.assertIs(s["UseUniqueFilenames"], False)
        self.assertIs(s["NetworkOptimization"], True)
        self.assertEqual(s["AudioCodec"], "aac")
        self.assertEqual(s["VideoQuality"], 8000)
        # Bitrate is the LAST call so nothing overrides it.
        self.assertEqual(list(proj.settings_calls[-1]), ["VideoQuality"])

    def test_auto_ladder_unchanged(self):
        self.assertEqual(op.auto_bitrate_kbps(3840, 2160, 25), 8000)
        self.assertEqual(op.auto_bitrate_kbps(3840, 2160, 59.94), 16000)
        self.assertEqual(op.auto_bitrate_kbps(6144, 3240, 24), 12000)
        self.assertEqual(op.auto_bitrate_kbps(6144, 3240, 50), 20000)

    def test_no_param_means_default(self):
        self.assertEqual(op.profile_from_param(None).id, op.DEFAULT_PROFILE_ID)
        self.assertEqual(op.profile_from_param("").id, op.DEFAULT_PROFILE_ID)

    def test_builtin_cannot_be_redefined_by_caller(self):
        p = op.profile_from_param({"id": "builtin.h264-auto", "name": "x",
                                   "format": "exr", "codec": "evil"})
        self.assertEqual(p, op.default_profile())


class ValidationTests(unittest.TestCase):

    def test_containers_that_break_one_file_per_clip_are_rejected(self):
        for fmt in ("exr", "dpx", "tif", "mxf_op_atom", "mkv", "../../etc"):
            with self.subTest(fmt=fmt):
                with self.assertRaises(op.ProfileError):
                    profile(format=fmt)

    def test_allowed_containers(self):
        self.assertEqual(profile(format="mov").container.extension, ".mov")
        self.assertEqual(profile(format="mp4").container.extension, ".mp4")
        p = profile(format="mxf_op1a", codec="DNxHRLB", codec_label="DNxHR LB")
        self.assertEqual(p.container.extension, ".mxf")

    def test_bad_values(self):
        bad = [
            dict(bitrate_mode="fixed", bitrate_kbps=10),
            dict(bitrate_mode="fixed", bitrate_kbps="lots"),
            dict(bitrate_mode="quality"),                 # refused by Resolve 21.2
            dict(bitrate_mode="turbo"),
            dict(resolution="double"),
            dict(audio_codec="mp3"),
            dict(encoding_profile="Main10"),              # H.264 has no Main10
            dict(name="   "),
            dict(codec="H264; rm -rf /"),
            dict(id="builtin.sneaky"),                    # reserved prefix
            dict(id="has spaces"),
            dict(format="mxf_op1a", codec="DNxHRLB", audio_codec="aac"),
        ]
        for kw in bad:
            with self.subTest(kw=kw):
                with self.assertRaises(op.ProfileError):
                    profile(**kw)

    def test_name_is_cleaned_and_id_generated(self):
        p = profile(name="  Half\tres\x07  proxies  ")
        self.assertEqual(p.name, "Half res proxies")
        self.assertTrue(p.id.startswith("user."))

    def test_unused_bitrate_fields_are_dropped(self):
        p = profile(bitrate_mode="auto", bitrate_kbps=99999)
        self.assertEqual(p.bitrate_kbps, 0)


class ResolveMatchingTests(unittest.TestCase):

    def test_exact_ids(self):
        r = resolved(profile(codec="ProRes422P", codec_label=""))
        self.assertEqual((r.format_id, r.codec_id), ("mov", "ProRes422P"))
        self.assertEqual(r.codec_label, "Apple ProRes 422 Proxy")
        self.assertTrue(r.verified)

    def test_matches_by_description_when_ids_differ(self):
        # A Resolve version with different ids still matches by description.
        codecs = {"mov": {"Apple ProRes 422 Proxy": "apcoX", "H.264": "h264_vt"}}
        r = resolved(profile(codec="ProRes422Proxy", codec_label="Apple ProRes 422 Proxy"),
                     codecs=codecs)
        self.assertEqual(r.codec_id, "apcoX")
        r = resolved(profile(), codecs=codecs)
        self.assertEqual(r.codec_id, "h264_vt")

    def test_matches_format_by_label(self):
        formats = {"QuickTime": "quicktime_fmt", "MXF OP1A": "mxf", "MXF OP-Atom": "mxf_atom"}
        codecs = {"mxf": {"DNxHR LB": "DNxHRLB"}, "quicktime_fmt": {"H.264": "H264"}}
        r = resolved(profile(format="mxf_op1a", codec="DNxHRLB", codec_label="DNxHR LB"),
                     formats=formats, codecs=codecs)
        self.assertEqual((r.format_id, r.extension), ("mxf", ".mxf"))
        self.assertEqual(resolved(profile(), formats=formats, codecs=codecs).format_id,
                         "quicktime_fmt")

    def test_missing_codec_is_an_error_naming_the_alternatives(self):
        p = profile(format="mp4", codec="ProRes422LT", codec_label="Apple ProRes 422 LT")
        with self.assertRaises(op.ProfileError) as cm:
            resolved(p)
        self.assertIn("H.264", str(cm.exception))
        self.assertIn("MP4", str(cm.exception))

    def test_nothing_reported_is_unverifiable_not_an_error(self):
        with self.assertRaises(op.ProfileUnverifiable):
            op.resolve_against(profile(), {}, lambda f: {})
        with self.assertRaises(op.ProfileUnverifiable):
            op.resolve_against(profile(), FORMATS, lambda f: {})

    def test_render_options_lists_only_proxy_containers(self):
        opts = op.list_render_options(FORMATS, lambda f: CODECS.get(f, {}))
        self.assertEqual([o["label"] for o in opts], ["QuickTime", "MP4", "MXF OP1A"])
        mov = opts[0]
        fams = {c["label"]: c["family"] for c in mov["codecs"]}
        self.assertEqual(fams["H.265"], "h265")
        self.assertEqual(fams["Apple ProRes 422 LT"], "prores")
        self.assertEqual(fams["DNxHR LB"], "dnxhr")
        self.assertTrue(next(c for c in mov["codecs"] if c["label"] == "H.264")["long_gop"])

    def test_check_profile_statuses(self):
        proj = FakeProject()
        self.assertEqual(op.check_profile(proj, op.default_profile())["status"], "ok")
        bad = profile(format="mp4", codec="ProRes422LT", codec_label="Apple ProRes 422 LT")
        self.assertEqual(op.check_profile(proj, bad)["status"], "error")
        self.assertEqual(op.check_profile(None, op.default_profile())["status"], "unverified")
        self.assertEqual(op.check_profile(FakeProject(formats={}), op.default_profile())["status"],
                         "unverified")


class ApplyTests(unittest.TestCase):

    def apply(self, p, proj=None, **kw):
        proj = proj or FakeProject()
        args = dict(width=3840, height=2160, fps=25.0, target_dir="/out")
        args.update(kw)
        err, warns = op.apply_to_project(proj, resolved(p), **args)
        return proj, err, warns

    def test_prores_gets_no_bitrate_and_keeps_pcm_default(self):
        proj, err, _ = self.apply(profile(codec="ProRes422Proxy",
                                          codec_label="Apple ProRes 422 Proxy"))
        self.assertIsNone(err)
        self.assertNotIn("VideoQuality", proj.settings)
        self.assertNotIn("AudioCodec", proj.settings)
        self.assertIs(proj.settings["UseUniqueFilenames"], False)

    def test_fixed_bitrate_and_encoding_profile(self):
        proj, _, _ = self.apply(profile(codec="H265", codec_label="H.265",
                                        bitrate_mode="fixed", bitrate_kbps=6000,
                                        encoding_profile="Main10"))
        self.assertEqual(proj.settings["VideoQuality"], 6000)
        self.assertEqual(proj.settings["EncodingProfile"], "Main10")

    def test_intra_classes_are_not_long_gop(self):
        # Resolve 21.2's MXF list: AVC-Intra must not get the auto bitrate.
        self.assertEqual(op.codec_family("PanasonicAVCIntra_4k_C100", "AVC Intra 4K Class 100"), "other")
        self.assertEqual(op.codec_family("H264", "H.264"), "h264")
        self.assertEqual(op.codec_family("DNxHRLB", "Avid DNxHR LB 12-bit"), "dnxhr")
        self.assertEqual(op.codec_family("ProRes422P", "Apple ProRes 422 Proxy"), "prores")

    def test_scaled_output_keeps_aspect_and_even_size(self):
        proj, _, _ = self.apply(profile(resolution="half"), width=4096, height=2160)
        self.assertEqual((proj.settings["FormatWidth"], proj.settings["FormatHeight"]), (2048, 1080))
        self.assertEqual(op.output_dimensions(profile(resolution="quarter"), 6144, 3240), (1536, 810))
        self.assertEqual(op.output_dimensions(profile(resolution="half"), 1366, 766), (684, 384))
        # Frame rate is never changed by a profile.
        self.assertEqual(proj.settings["FrameRate"], 25.0)
        # Auto bitrate follows the OUTPUT size.
        proj, _, _ = self.apply(profile(resolution="half"), width=7680, height=4320, fps=24)
        self.assertEqual(proj.settings["VideoQuality"], 8000)     # UHD out
        proj, _, _ = self.apply(profile(), width=7680, height=4320, fps=24)
        self.assertEqual(proj.settings["VideoQuality"], 12000)    # 8K out

    def test_mxf_has_no_network_optimization(self):
        proj, err, _ = self.apply(profile(format="mxf_op1a", codec="DNxHRLB",
                                          codec_label="DNxHR LB"))
        self.assertIsNone(err)
        self.assertNotIn("NetworkOptimization", proj.settings)

    def test_codec_not_taken_is_an_error(self):
        proj = FakeProject(accept_codec=False)
        proj.current = {"format": "mov", "codec": "H264"}
        _, err, _ = self.apply(profile(codec="ProRes422Proxy",
                                       codec_label="Apple ProRes 422 Proxy"), proj=proj)
        self.assertIn("didn't accept", err)
        self.assertEqual(proj.settings_calls, [], "settings applied for a refused codec")

    def test_readback_wins_over_return_value(self):
        # Set returns False but Resolve did switch: proceed.
        class Quirky(FakeProject):
            def SetCurrentRenderFormatAndCodec(self, fmt, codec):
                super().SetCurrentRenderFormatAndCodec(fmt, codec)
                return False
        _, err, _ = self.apply(op.default_profile(), proj=Quirky())
        self.assertIsNone(err)

    def test_refused_optional_settings_are_warnings(self):
        proj = FakeProject(refuse_keys={"AudioCodec", "VideoQuality"})
        _, err, warns = self.apply(op.default_profile(), proj=proj)
        self.assertIsNone(err)
        self.assertEqual(len(warns), 2)
        self.assertEqual(proj.settings["TargetDir"], "/out")


class EstimateTests(unittest.TestCase):

    def clips(self, n=1, **kw):
        attrs = dict(duration_sec=600, width=3840, height=2160, fps=23.976,
                     audio_channels=2)
        attrs.update(kw)
        return [SimpleNamespace(**attrs) for _ in range(n)]

    def test_relative_sizes(self):
        clips = self.clips()
        h264 = op.estimate_output_gb(op.default_profile(), clips)
        prores = op.estimate_output_gb(op._BUILTIN_BY_ID["builtin.prores-proxy"], clips)
        lt = op.estimate_output_gb(op._BUILTIN_BY_ID["builtin.prores-lt"], clips)
        self.assertLess(h264, prores)
        self.assertLess(prores, lt)
        # 10 min UHD 23.976 H.264 @ 8 Mbps + 2ch AAC ≈ 0.6 GB.
        self.assertAlmostEqual(h264, 0.595, delta=0.02)
        # ProRes Proxy UHD24 ≈ 4 x 45 Mbps x 0.8 ≈ 144 Mbps ≈ 10 GB per 10 min.
        self.assertAlmostEqual(prores, 10.1, delta=0.5)

    def test_half_res_is_smaller_for_fixed_rate_codecs(self):
        clips = self.clips()
        full = op.estimate_output_gb(profile(codec="ProRes422Proxy"), clips)
        half = op.estimate_output_gb(profile(codec="ProRes422Proxy", resolution="half"), clips)
        self.assertLess(half, full / 3)

    def test_unknown_clip_specs_use_fallbacks(self):
        clips = self.clips(width=None, height=None, fps=None, audio_channels=None)
        self.assertGreater(op.estimate_output_gb(op.default_profile(), clips), 0)
        self.assertEqual(op.estimate_output_gb(op.default_profile(),
                                               self.clips(duration_sec=None)), 0)


class EmotionStudiosProfileTests(unittest.TestCase):
    def setUp(self):
        self.profile = op.profile_from_param(op.EMOTION_STUDIOS_PROFILE_ID)

    def test_locked_profile_and_bitrate_boundaries(self):
        self.assertIs(op.profile_from_param({"id": self.profile.id, "codec": "H264"}),
                      self.profile)
        self.assertEqual((self.profile.format, self.profile.codec, self.profile.resolution),
                         ("mov", "H265", "source"))
        self.assertEqual(self.profile.audio_channel_mode, "same_as_source")
        self.assertFalse(self.profile.renames_output)
        cases = {1080: 4000, 1499: 4000, 1500: 4000, 1501: 8000,
                 2500: 8000, 2501: 10000, 3500: 10000, 3501: 16000,
                 4500: 16000, 4501: 16000, 5760: 16000}
        for height, bitrate in cases.items():
            with self.subTest(height=height):
                self.assertEqual(op.video_quality_value(self.profile, "h265", 3840, height, 60),
                                 bitrate)

    def test_applies_locked_settings_to_resolve_and_fails_if_rate_is_refused(self):
        proj = FakeProject()
        resolved = op.resolve_for_project(proj, self.profile)
        error, warnings = op.apply_to_project(proj, resolved, width=4096, height=2160,
                                             fps=23.976, target_dir="/tmp/proxy",
                                             source_has_audio=False)
        self.assertIsNone(error)
        self.assertEqual(warnings, [])
        self.assertEqual(proj.current, {"format": "mov", "codec": "H265"})
        self.assertEqual((proj.settings["FormatWidth"], proj.settings["FormatHeight"]),
                         (4096, 2160))
        self.assertEqual(proj.settings["VideoQuality"], 8000)
        self.assertFalse(proj.settings["ExportAudio"])
        self.assertFalse(proj.settings["UseUniqueFilenames"])

        rejecting = FakeProject(refuse_keys={"VideoQuality"})
        error, _ = op.apply_to_project(rejecting, resolved, width=4096, height=2160,
                                       fps=23.976, target_dir="/tmp/proxy")
        self.assertIn("refused the Emotion Studios target of 8 Mbps", error)


class StorageTests(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ptx_profiles_")
        self.path = Path(self.dir) / "sub" / "output_profiles.json"

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_missing_file_gives_builtins_and_default(self):
        listing = op.load_profiles(self.path)
        self.assertEqual(listing["selected_id"], op.DEFAULT_PROFILE_ID)
        self.assertEqual([p["id"] for p in listing["profiles"]],
                         [p.id for p in op.BUILTIN_PROFILES])
        self.assertTrue(all(p["summary"] for p in listing["profiles"]))

    def test_round_trip(self):
        user = {"id": "user.half", "name": "Half res H.264", "format": "mov",
                "codec": "H264", "codec_label": "H.264", "resolution": "half"}
        saved = op.save_profiles([user], "user.half", self.path)
        self.assertEqual(saved["selected_id"], "user.half")
        on_disk = json.loads(self.path.read_text())
        self.assertEqual([p["id"] for p in on_disk["profiles"]], ["user.half"])
        self.assertNotIn("builtin", on_disk["profiles"][0])
        loaded = op.load_profiles(self.path)
        self.assertEqual(loaded["selected_id"], "user.half")
        self.assertEqual(loaded["profiles"][-1]["resolution"], "half")
        self.assertEqual(op.profile_from_param("user.half", self.path).name, "Half res H.264")

    def test_builtins_echoed_back_are_not_saved(self):
        echoed = [p.to_dict() for p in op.BUILTIN_PROFILES]
        op.save_profiles(echoed, "builtin.prores-proxy", self.path)
        on_disk = json.loads(self.path.read_text())
        self.assertEqual(on_disk["profiles"], [])
        self.assertEqual(on_disk["selected_id"], "builtin.prores-proxy")

    def test_invalid_save_writes_nothing(self):
        op.save_profiles([{"id": "user.a", "name": "A", "format": "mov", "codec": "H264"}],
                         "user.a", self.path)
        before = self.path.read_text()
        with self.assertRaises(op.ProfileError):
            op.save_profiles([{"id": "user.b", "name": "B", "format": "exr", "codec": "x"}],
                             None, self.path)
        with self.assertRaises(op.ProfileError):
            dup = {"id": "user.c", "name": "C", "format": "mov", "codec": "H264"}
            op.save_profiles([dup, dup], None, self.path)
        self.assertEqual(self.path.read_text(), before)

    def test_unknown_selection_falls_back_to_default(self):
        saved = op.save_profiles([], "user.gone", self.path)
        self.assertEqual(saved["selected_id"], op.DEFAULT_PROFILE_ID)

    def test_studio_mode_is_separate_from_the_saved_profile_selection(self):
        saved = op.save_profiles([], op.EMOTION_STUDIOS_PROFILE_ID, self.path)
        self.assertEqual(saved["selected_id"], op.DEFAULT_PROFILE_ID)
        self.assertNotIn(op.EMOTION_STUDIOS_PROFILE_ID, self.path.read_text())

    def test_bad_entries_skipped_on_load(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"version": 1, "selected_id": "user.bad", "profiles": [
            {"id": "user.ok", "name": "OK", "format": "mov", "codec": "H264"},
            {"id": "user.bad", "name": "Bad", "format": "exr", "codec": "x"},
            {"id": "user.ok", "name": "Dup", "format": "mov", "codec": "H264"},
        ]}))
        listing = op.load_profiles(self.path)
        ids = [p["id"] for p in listing["profiles"]]
        self.assertIn("user.ok", ids)
        self.assertNotIn("user.bad", ids)
        self.assertEqual(ids.count("user.ok"), 1)
        self.assertEqual(len(listing["warnings"]), 2)
        self.assertEqual(listing["selected_id"], op.DEFAULT_PROFILE_ID)

    def test_unreadable_file_is_moved_aside_not_lost(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json")
        listing = op.load_profiles(self.path)
        self.assertTrue(listing["warnings"])
        op.save_profiles([], None, self.path)
        asides = [f for f in os.listdir(self.path.parent) if ".unreadable-" in f]
        self.assertEqual(len(asides), 1)
        self.assertEqual((self.path.parent / asides[0]).read_text(), "{not json")

    def test_env_override(self):
        with mock.patch.dict(os.environ, {"PROXY_TRANSCODER_PROFILES": str(self.path)}):
            self.assertEqual(op.profiles_path(), self.path)


class EngineIntegrationTests(unittest.TestCase):
    """Detection, verification and render_proxies honour the profile."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_profile_engine_")
        self.card = fx.make_canon_cinema_card(self.root, model="C400", letter="F", xfvc=2)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _scan(self):
        cards = scan_input_folder(self.root)
        for c in cards[0].clips:
            c.width, c.height, c.fps, c.audio_channels = 3840, 2160, 23.976, 2
            c.duration_sec = 60
        return cards

    def test_mxf_proxies_count_as_existing(self):
        cards = self._scan()
        pdir = derive_proxy_dir(cards[0])
        for clip in cards[0].clips:
            fx.write_proxy_file(pdir, Path(clip.filename).stem, ext=".mxf")
        engine._detect_existing_proxies(cards, Path(self.root))
        self.assertEqual(cards[0].proxy_status, "complete")

    def test_post_render_counts_only_the_profiles_extension(self):
        out = os.path.join(self.root, "out")
        fx.write_proxy_file(out, "A001C001", ext=".mov")   # stale, other profile
        fx.write_proxy_file(out, "A001C002", ext=".mxf")
        r = engine.RenderResult(
            timeline_name="t", card_id="A001", camera_label="C400", output_dir=out,
            source_clip_count=2, _expected_stems={"A001C001", "A001C002"},
            _output_extensions=frozenset({".mxf"}))
        self.assertEqual(engine._post_render_cleanup(r).output_clip_count, 1)

    def test_render_applies_profile_and_queues_jobs(self):
        specs = build_timeline_specs(self._scan())
        proj = FakeProject()
        resolve = FakeResolve(proj)
        p = op._BUILTIN_BY_ID["builtin.prores-proxy"]
        results = render_proxies(resolve, specs, self.root, profile=p)
        self.assertTrue(all(r.success for r in results), [r.error for r in results])
        self.assertEqual(proj.jobs, len(specs))
        self.assertEqual(proj.current["codec"], "ProRes422P")
        self.assertEqual(proj.preset, "Premiere XML")
        self.assertNotIn("VideoQuality", proj.settings)
        self.assertEqual(results[0]._output_extensions, frozenset({".mov"}))

    def test_legacy_bitrate_param_still_fixes_bitrate(self):
        specs = build_timeline_specs(self._scan())
        proj = FakeProject()
        render_proxies(FakeResolve(proj), specs, self.root, bitrate=5000)
        self.assertEqual(proj.settings["VideoQuality"], 5000)
        self.assertEqual(proj.current["codec"], "H264")

    def test_unrenderable_profile_stops_before_creating_anything(self):
        specs = build_timeline_specs(self._scan())
        proj = FakeProject(codecs={"mov": {"H.264": "H264"}})
        resolve = FakeResolve(proj)
        with self.assertRaises(op.ProfileError):
            render_proxies(resolve, specs, self.root,
                           profile=op._BUILTIN_BY_ID["builtin.prores-lt"])
        self.assertEqual(resolve.created, [])
        self.assertEqual(proj.jobs, 0)

    def test_codec_refused_per_job_is_not_queued(self):
        specs = build_timeline_specs(self._scan())
        proj = FakeProject(accept_codec=False)
        results = render_proxies(FakeResolve(proj), specs, self.root,
                                 profile=op._BUILTIN_BY_ID["builtin.prores-proxy"])
        self.assertEqual(proj.jobs, 0)
        self.assertTrue(all(not r.success and "didn't accept" in r.error for r in results))

    def test_preflight_estimate_uses_profile(self):
        cards = self._scan()
        out = os.path.join(self.root, "out")
        os.makedirs(out)
        h264 = engine.run_preflight_checks(cards, out, self.root, 0,
                                           profile=op.default_profile())
        prores = engine.run_preflight_checks(cards, out, self.root, 0,
                                             profile=op._BUILTIN_BY_ID["builtin.prores-proxy"])
        self.assertGreater(prores.disk_space_needed_gb, h264.disk_space_needed_gb * 5)
        self.assertIsNone(h264.space_error)

    def test_disk_space_error(self):
        self.assertIsNone(engine.disk_space_error(10, 0))      # unknown free space
        self.assertIsNone(engine.disk_space_error(10, 100))
        self.assertIn("Insufficient", engine.disk_space_error(95, 100))


if __name__ == "__main__":
    unittest.main()
