"""
v2 engine (Phase 1): output spec, audio, naming, raster, verification.

What has to hold:

  * New profile fields (raster fit/custom, audio channel mode / depth / rate,
    file name prefix/suffix, burn-in, color/gamma tags) default to the old
    behaviour, so profiles saved by an older app load unchanged, and every
    value is validated (a prefix/suffix can never become a path).
  * Raster sizing keeps aspect, never upscales, and is always even.
  * Resolve gets the frame rate and size on the project BEFORE the timeline
    is created, clip audio mapping before the timeline too, and refused
    settings become warnings, never crashes.
  * A prefix/suffix profile renders into a staging folder and only verified
    files are renamed into place; detection, resume and cleanup recognize the
    renamed proxies.
  * A proxy of a clip with audio that came out with no sound track is flagged.
  * read_clip_properties puts the user back in the project they had open.
  * The bridge logs to ~/Library/Logs/ProxyTranscoder/bridge.log.

No real Resolve and no real media: fakes record what the engine asks.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
import output_profiles as op
import resolve_proxy_transcode as engine
from proxy_verify import probe_proxy
from resolve_proxy_transcode import (
    build_timeline_specs,
    derive_proxy_dir,
    prepare_render,
    render_proxies,
    run_preflight_checks,
    scan_input_folder,
)
from tests import fixtures as fx
from tests.test_output_profiles import CODECS, FORMATS, FakeProject, resolved

BRIDGE = Path(__file__).resolve().parent.parent / "ProxyTranscoder" / "Resources" / "PythonBridge" / "bridge.py"


def profile(**kw):
    base = dict(name="Test", format="mov", codec="H264", codec_label="H.264")
    base.update(kw)
    return op.normalize_profile(base)


def _real(p):
    return os.path.realpath(str(p))


# ---------------------------------------------------------------------------
# Profile schema
# ---------------------------------------------------------------------------

class SchemaTests(unittest.TestCase):

    def test_old_profile_dict_loads_with_safe_defaults(self):
        p = profile()   # no v2 keys at all, like an older saved file
        self.assertEqual((p.max_width, p.max_height), (0, 0))
        self.assertEqual(p.audio_channel_mode, "same_as_source")
        self.assertEqual((p.audio_bit_depth, p.audio_sample_rate), (0, 0))
        self.assertEqual((p.filename_prefix, p.filename_suffix), ("", ""))
        self.assertEqual((p.data_burn_in, p.color_space_tag, p.gamma_tag), ("", "", ""))
        self.assertFalse(p.renames_output)

    def test_valid_v2_values(self):
        p = profile(resolution="custom", max_width=1280, max_height=0,
                    audio_codec="lpcm", audio_channel_mode="mono_tracks",
                    audio_bit_depth=24, audio_sample_rate=48000,
                    filename_prefix="PX-", filename_suffix="_Proxy.v2",
                    data_burn_in="Same as project", color_space_tag="Rec.709",
                    gamma_tag="Gamma 2.4")
        self.assertEqual(p.max_width, 1280)
        self.assertEqual(p.audio_channel_mode, "mono_tracks")
        self.assertEqual(p.filename_suffix, "_Proxy.v2")
        self.assertTrue(p.renames_output)
        self.assertEqual(p.gamma_tag, "Gamma 2.4")
        # Strings from JSON are accepted for numeric fields.
        self.assertEqual(profile(audio_sample_rate="44100").audio_sample_rate, 44100)

    def test_max_dims_only_kept_for_custom(self):
        p = profile(resolution="fit_1080p", max_width=1280, max_height=720)
        self.assertEqual((p.max_width, p.max_height), (0, 0))

    def test_bad_v2_values(self):
        bad = [
            dict(resolution="custom"),                         # no limit given
            dict(resolution="custom", max_width=1281),         # odd
            dict(resolution="custom", max_width=32),           # too small
            dict(resolution="custom", max_height=9000),        # too big
            dict(resolution="custom", max_width="wide"),
            dict(resolution="custom", max_width=True),
            dict(resolution="fit_4k"),
            dict(audio_channel_mode="surround"),
            dict(audio_bit_depth=32),
            dict(audio_sample_rate=96000),
            dict(filename_suffix="../x"),
            dict(filename_suffix="a/b"),
            dict(filename_prefix=".."),
            dict(filename_prefix="a..b"),
            dict(filename_prefix=".hidden"),
            dict(filename_suffix="end."),
            dict(filename_suffix="x" * 33),
            dict(filename_suffix="has space"),
            dict(filename_prefix="\x00"),
            dict(data_burn_in="Always"),
            dict(color_space_tag="Rec.709; rm -rf"),
            dict(gamma_tag="g" * 65),
        ]
        for kw in bad:
            with self.subTest(kw=kw):
                with self.assertRaises(op.ProfileError):
                    profile(**kw)

    def test_save_and_load_round_trip_new_fields(self):
        d = tempfile.mkdtemp(prefix="ptx_v2_store_")
        try:
            path = Path(d) / "output_profiles.json"
            raw = {"id": "user.v2", "name": "Dailies", "format": "mov",
                   "codec": "H264", "codec_label": "H.264",
                   "resolution": "custom", "max_width": 1920, "max_height": 1080,
                   "audio_channel_mode": "stereo", "audio_sample_rate": 48000,
                   "filename_suffix": "_Proxy", "color_space_tag": "Rec.709"}
            op.save_profiles([raw], "user.v2", path=path)
            loaded = op.load_profiles(path)
            saved = loaded["profiles"][-1]
            for k in ("resolution", "max_width", "max_height", "audio_channel_mode",
                      "audio_sample_rate", "filename_suffix", "color_space_tag"):
                self.assertEqual(saved[k], raw[k], k)
            self.assertEqual(loaded["selected_id"], "user.v2")
            self.assertEqual(op.profile_from_param("user.v2", path).filename_suffix, "_Proxy")
        finally:
            shutil.rmtree(d, ignore_errors=True)


class BuiltinTests(unittest.TestCase):

    def test_builtins_keep_existing_ids(self):
        ids = [p.id for p in op.BUILTIN_PROFILES]
        self.assertEqual(ids[:4], ["builtin.h264-auto", "builtin.h265-auto",
                                   "builtin.prores-proxy", "builtin.prores-lt"])
        self.assertEqual(ids[4:], ["builtin.prores-proxy-1080p", "builtin.h264-1080p-proxy",
                                   op.EMOTION_STUDIOS_PROFILE_ID])
        for p in op.BUILTIN_PROFILES[:4]:
            self.assertEqual(p.resolution, "source")
            self.assertFalse(p.renames_output)
            self.assertEqual(p.audio_channel_mode, "same_as_source")
        self.assertEqual(op.default_profile().id, "builtin.h264-auto")

    def test_new_builtins(self):
        pp = op._BUILTIN_BY_ID["builtin.prores-proxy-1080p"]
        self.assertEqual((pp.name, pp.format, pp.codec), ("ProRes 422 Proxy (1080p)", "mov", "ProRes422P"))
        self.assertEqual((pp.resolution, pp.audio_codec), ("fit_1080p", "lpcm"))
        self.assertEqual((pp.audio_bit_depth, pp.audio_sample_rate), (24, 48000))
        self.assertEqual(pp.filename_suffix, "_Proxy")
        hp = op._BUILTIN_BY_ID["builtin.h264-1080p-proxy"]
        self.assertEqual((hp.name, hp.codec, hp.resolution), ("H.264 1080p (_Proxy)", "H264", "fit_1080p"))
        self.assertEqual(hp.filename_suffix, "_Proxy")
        self.assertEqual(op.audio_codec_value(hp, hp.family), "aac")
        # Both render on a Resolve offering the standard codecs.
        for p in (pp, hp):
            self.assertEqual(op.check_profile(FakeProject(), p)["status"], "ok")


# ---------------------------------------------------------------------------
# Raster, naming, description, estimate
# ---------------------------------------------------------------------------

class RasterTests(unittest.TestCase):

    def dims(self, w, h, **kw):
        return op.output_dimensions(profile(**kw), w, h)

    def test_fit_1080p(self):
        self.assertEqual(self.dims(3840, 2160, resolution="fit_1080p"), (1920, 1080))
        self.assertEqual(self.dims(4096, 2160, resolution="fit_1080p"), (1920, 1012))
        self.assertEqual(self.dims(1080, 1920, resolution="fit_1080p"), (608, 1080))   # portrait
        self.assertEqual(self.dims(6144, 3240, resolution="fit_1080p"), (1920, 1012))
        # Never upscaled: smaller sources are left alone.
        self.assertEqual(self.dims(1280, 720, resolution="fit_1080p"), (1280, 720))
        self.assertEqual(self.dims(1920, 1080, resolution="fit_1080p"), (1920, 1080))

    def test_fit_720p(self):
        self.assertEqual(self.dims(3840, 2160, resolution="fit_720p"), (1280, 720))
        self.assertEqual(self.dims(2048, 858, resolution="fit_720p"), (1280, 536))
        self.assertEqual(self.dims(960, 540, resolution="fit_720p"), (960, 540))

    def test_custom(self):
        self.assertEqual(self.dims(3840, 2160, resolution="custom", max_width=1280), (1280, 720))
        self.assertEqual(self.dims(3840, 2160, resolution="custom", max_height=540), (960, 540))
        self.assertEqual(self.dims(4096, 2160, resolution="custom",
                                   max_width=2000, max_height=1000), (1896, 1000))
        self.assertEqual(self.dims(1280, 720, resolution="custom", max_width=4096), (1280, 720))

    def test_always_even_at_least_two_and_within_box(self):
        for w, h in ((4097, 2161), (10000, 3), (3, 10000), (7680, 4320), (1999, 1001)):
            for kw in (dict(resolution="fit_1080p"), dict(resolution="fit_720p"),
                       dict(resolution="custom", max_width=640)):
                with self.subTest(w=w, h=h, kw=kw):
                    ow, oh = self.dims(w, h, **kw)
                    if (ow, oh) != (w, h):
                        self.assertEqual((ow % 2, oh % 2), (0, 0))
                    self.assertGreaterEqual(min(ow, oh), 2)
                    self.assertLessEqual(ow, w)
                    self.assertLessEqual(oh, h)

    def test_old_modes_and_unknown_size_unchanged(self):
        self.assertEqual(self.dims(4096, 2160, resolution="half"), (2048, 1080))
        self.assertEqual(self.dims(4096, 2160), (4096, 2160))
        self.assertEqual(self.dims(0, 0, resolution="fit_1080p"), (0, 0))

    def test_preview_dimensions(self):
        self.assertEqual(op.preview_dimensions(profile(resolution="fit_1080p")), (1920, 1012))
        self.assertEqual(op.preview_dimensions(profile(), 1920, 1080), (1920, 1080))

    def test_render_applies_scaled_size(self):
        proj = FakeProject()
        op.apply_to_project(proj, resolved(profile(resolution="fit_720p")),
                            width=3840, height=2160, fps=25.0, target_dir="/o")
        self.assertEqual((proj.settings["FormatWidth"], proj.settings["FormatHeight"]), (1280, 720))


class NamingAndDescribeTests(unittest.TestCase):

    def test_expected_proxy_stem(self):
        self.assertEqual(op.expected_proxy_stem(profile(), "A001C003"), "A001C003")
        self.assertEqual(op.expected_proxy_stem(None, "A001C003"), "A001C003")
        self.assertEqual(op.expected_proxy_stem(
            profile(filename_prefix="PX_", filename_suffix="_Proxy"), "A001C003"),
            "PX_A001C003_Proxy")

    def test_describe(self):
        self.assertEqual(op.describe(op.default_profile()),
                         "QuickTime · H.264 · auto bitrate · source size · AAC")
        s = op.describe(op._BUILTIN_BY_ID["builtin.prores-proxy-1080p"])
        self.assertIn("fit 1080p", s)
        self.assertIn("PCM 24-bit 48 kHz", s)
        self.assertIn("<clip>_Proxy", s)
        self.assertIn("no audio", op.describe(profile(audio_channel_mode="none")))
        self.assertIn("mono tracks", op.describe(profile(audio_channel_mode="mono_tracks")))
        self.assertIn("fit 1280x720", op.describe(profile(resolution="custom", max_width=1280,
                                                          max_height=720)))
        self.assertIn("max 960 wide", op.describe(profile(resolution="custom", max_width=960)))
        # AAC ignores bit depth, so it isn't shown.
        self.assertNotIn("16-bit", op.describe(profile(audio_codec="aac", audio_bit_depth=16)))

    def test_to_dict_has_new_fields(self):
        d = op._BUILTIN_BY_ID["builtin.h264-1080p-proxy"].to_dict()
        self.assertEqual(d["filename_suffix"], "_Proxy")
        self.assertEqual(d["resolution"], "fit_1080p")
        self.assertIn("audio_channel_mode", d)


class EstimateTests(unittest.TestCase):

    def clips(self, **kw):
        attrs = dict(duration_sec=600, width=3840, height=2160, fps=23.976, audio_channels=8)
        attrs.update(kw)
        return [SimpleNamespace(**attrs)]

    def test_no_audio_and_stereo_are_smaller(self):
        clips = self.clips()
        full = op.estimate_output_gb(profile(), clips)
        none = op.estimate_output_gb(profile(audio_channel_mode="none"), clips)
        stereo = op.estimate_output_gb(profile(audio_channel_mode="stereo"), clips)
        self.assertLess(none, stereo)
        self.assertLess(stereo, full)
        # 8 ch AAC over 10 minutes is 8 x 256 kbps x 600 s ≈ 0.143 GB.
        self.assertAlmostEqual(full - none, 8 * 256e3 * 600 / 8 / 1024 ** 3, places=4)

    def test_pcm_depth_and_rate(self):
        clips = self.clips()
        hi = op.estimate_output_gb(profile(codec="ProRes422P", audio_codec="lpcm"), clips)
        lo = op.estimate_output_gb(profile(codec="ProRes422P", audio_codec="lpcm",
                                           audio_bit_depth=16, audio_sample_rate=44100), clips)
        self.assertLess(lo, hi)
        diff_kbps = 8 * (48 * 24 - 44.1 * 16)
        self.assertAlmostEqual(hi - lo, diff_kbps * 1000 * 600 / 8 / 1024 ** 3, places=4)

    def test_fit_1080p_is_smaller_for_prores(self):
        clips = self.clips()
        src = op.estimate_output_gb(op._BUILTIN_BY_ID["builtin.prores-proxy"], clips)
        hd = op.estimate_output_gb(op._BUILTIN_BY_ID["builtin.prores-proxy-1080p"], clips)
        self.assertLess(hd, src / 3)


# ---------------------------------------------------------------------------
# apply_to_project and audio mapping
# ---------------------------------------------------------------------------

class ApplyV2Tests(unittest.TestCase):

    def apply(self, p, proj=None):
        proj = proj or FakeProject()
        err, warns = op.apply_to_project(proj, resolved(p), width=3840, height=2160,
                                         fps=25.0, target_dir="/out")
        return proj, err, warns

    def test_default_profile_adds_no_new_calls(self):
        proj, err, warns = self.apply(op.default_profile())
        self.assertIsNone(err)
        self.assertEqual(warns, [])
        self.assertIs(proj.settings["ExportAudio"], True)
        for key in ("AudioBitDepth", "AudioSampleRate", "DataBurnIn", "ColorSpaceTag", "GammaTag"):
            self.assertNotIn(key, proj.settings)

    def test_no_audio(self):
        proj, _, _ = self.apply(profile(audio_channel_mode="none", audio_sample_rate=48000))
        self.assertIs(proj.settings["ExportAudio"], False)
        self.assertNotIn("AudioCodec", proj.settings)
        self.assertNotIn("AudioSampleRate", proj.settings)

    def test_pcm_depth_rate_and_tags_each_in_own_call(self):
        p = profile(codec="ProRes422P", codec_label="Apple ProRes 422 Proxy",
                    audio_codec="lpcm", audio_bit_depth=24, audio_sample_rate=48000,
                    data_burn_in="None", color_space_tag="Rec.709", gamma_tag="Rec.709-A")
        proj, err, warns = self.apply(p)
        self.assertIsNone(err)
        self.assertEqual(warns, [])
        for key, value in (("AudioCodec", "lpcm"), ("AudioBitDepth", 24),
                           ("AudioSampleRate", 48000), ("DataBurnIn", "None"),
                           ("ColorSpaceTag", "Rec.709"), ("GammaTag", "Rec.709-A")):
            self.assertIn({key: value}, proj.settings_calls)

    def test_bit_depth_skipped_for_aac(self):
        proj, _, _ = self.apply(profile(audio_codec="aac", audio_bit_depth=16))
        self.assertNotIn("AudioBitDepth", proj.settings)
        # PCM by Resolve default (ProRes, audio auto) does get it.
        proj, _, _ = self.apply(profile(codec="ProRes422P", audio_bit_depth=16))
        self.assertEqual(proj.settings["AudioBitDepth"], 16)

    def test_refused_settings_are_warnings_and_bitrate_stays_last(self):
        proj = FakeProject(refuse_keys={"AudioSampleRate", "GammaTag", "DataBurnIn"})
        _, err, warns = self.apply(profile(audio_sample_rate=44100, gamma_tag="Gamma 2.4",
                                           data_burn_in="Same as project"), proj=proj)
        self.assertIsNone(err)
        self.assertEqual(len(warns), 3, warns)
        self.assertTrue(any("44100 Hz" in w for w in warns))
        self.assertTrue(any("gamma tag" in w for w in warns))
        self.assertEqual(list(proj.settings_calls[-1]), ["VideoQuality"])


class AudioMappingTests(unittest.TestCase):

    def test_build_audio_mapping(self):
        m = op.build_audio_mapping("mono_tracks", 4)
        self.assertEqual(sorted(m["track_mapping"]), ["1", "2", "3", "4"])
        self.assertEqual(m["track_mapping"]["3"], {"channel_idx": [3], "mute": False, "type": "mono"})
        self.assertEqual(op.build_audio_mapping("stereo", 8)["track_mapping"],
                         {"1": {"channel_idx": [1, 2], "mute": False, "type": "stereo"}})
        self.assertEqual(op.build_audio_mapping("stereo", 1)["track_mapping"]["1"]["channel_idx"],
                         [1, 1])
        for mode, n in (("mono_tracks", 0), ("stereo", 0), ("same_as_source", 4),
                        ("none", 4), ("mono_tracks", None), ("stereo", "x")):
            self.assertIsNone(op.build_audio_mapping(mode, n), (mode, n))
        json.dumps(op.build_audio_mapping("mono_tracks", 2))   # JSON-serializable

    def test_apply_audio_mapping_reads_embedded_channels(self):
        items = [_MappedItem("a.mov", embedded=6), _MappedItem("b.mov", embedded=None)]
        warns = engine._apply_audio_mapping(items, "mono_tracks", 2)
        self.assertEqual(warns, [])
        self.assertEqual(len(items[0].mapping["track_mapping"]), 6)
        self.assertEqual(len(items[1].mapping["track_mapping"]), 2)   # spec fallback

    def test_same_as_source_leaves_mapping_alone(self):
        item = _MappedItem("a.mov", embedded=4)
        self.assertEqual(engine._apply_audio_mapping([item], "same_as_source", 4), [])
        self.assertIsNone(item.mapping)

    def test_unsupported_or_refused_is_a_warning(self):
        warns = engine._apply_audio_mapping([SimpleNamespace()], "stereo", 2)
        self.assertEqual(len(warns), 1)
        self.assertIn("can't set clip audio mapping", warns[0])
        warns = engine._apply_audio_mapping([_MappedItem("x.mov", embedded=2, accept=False),
                                             _MappedItem("y.mov", embedded=2, boom=True)],
                                            "stereo", 2)
        self.assertEqual(len(warns), 1)
        self.assertIn("x.mov, y.mov", warns[0])


class _MappedItem:
    def __init__(self, name, embedded, accept=True, boom=False):
        self.name, self.embedded, self.accept, self.boom = name, embedded, accept, boom
        self.mapping = None

    def GetName(self):
        return self.name

    def GetAudioMapping(self):
        if self.embedded is None:
            return ""
        return json.dumps({"embedded_audio_channels": self.embedded, "track_mapping": {}})

    def SetAudioMapping(self, payload):
        if self.boom:
            raise RuntimeError("scripting error")
        self.mapping = json.loads(payload)
        return self.accept


# ---------------------------------------------------------------------------
# Small engine helpers
# ---------------------------------------------------------------------------

class HelperTests(unittest.TestCase):

    def test_format_resolve_fps(self):
        cases = {23.976: "23.976", 23.98: "23.976", 24000 / 1001: "23.976", 24.0: "24",
                 25.0: "25", 29.97: "29.97", 30000 / 1001: "29.97", 30.0: "30",
                 47.952: "47.952", 50.0: "50", 59.94: "59.94", 60.0: "60",
                 119.88: "119.88", 12.5: "12.5", 0: "", None: ""}
        for fps, want in cases.items():
            with self.subTest(fps=fps):
                self.assertEqual(engine._format_resolve_fps(fps), want)

    def test_select_premiere_preset(self):
        sel = engine._select_premiere_preset
        self.assertEqual(sel(["premiere xml (custom)", "Premiere XML", "YouTube"]), "Premiere XML")
        self.assertEqual(sel(["YouTube", "My PREMIERE XML"]), "My PREMIERE XML")
        self.assertEqual(sel(["Adobe Premiere Pro"]), "Adobe Premiere Pro")
        self.assertIsNone(sel(["YouTube", "H.264 Master"]))
        self.assertIsNone(sel(None))

    def test_staging_dir_name_is_safe(self):
        self.assertEqual(engine._staging_dir_name("C400_F0001"), ".ptx_staging_C400_F0001")
        name = engine._staging_dir_name("../evil/../x y")
        self.assertNotIn("/", name)
        self.assertTrue(name.startswith(".ptx_staging_"))


# ---------------------------------------------------------------------------
# Audio track verification
# ---------------------------------------------------------------------------

class AudioProbeTests(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ptx_v2_probe_")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_counts_sound_tracks_and_channels(self):
        for ch in (0, 1, 2, 6):
            pr = probe_proxy(fx.write_proxy_file(self.dir, f"c{ch}", audio_channels=ch))
            self.assertTrue(pr.complete)
            self.assertEqual(pr.audio_tracks, 1 if ch else 0)
            self.assertEqual(pr.audio_channels, ch)
        pr = probe_proxy(fx.write_proxy_file(self.dir, "m4", ext=".mp4", audio_channels=2))
        self.assertEqual((pr.audio_tracks, pr.audio_channels), (1, 2))

    def test_mxf_audio_not_read(self):
        pr = probe_proxy(fx.write_proxy_file(self.dir, "x", ext=".mxf"))
        self.assertTrue(pr.complete)
        self.assertIsNone(pr.audio_tracks)

    def test_default_signature_unchanged(self):
        pr = probe_proxy(fx.write_proxy_file(self.dir, "plain"))
        self.assertTrue(pr.complete)
        self.assertEqual(pr.audio_tracks, 0)
        self.assertAlmostEqual(pr.duration_sec, 10.0, places=3)

    def test_v2_sound_description_and_short_entry(self):
        import struct
        path = fx.write_proxy_file(self.dir, "v2", audio_channels=2)
        with open(path, "rb") as fh:
            data = bytearray(fh.read())
        # Rewrite the sample entry as v2: version 2, the 16-bit count = 3,
        # the real count (8) as uint32 at byte 48 of the entry.
        at = data.find(b"lpcm") - 4
        size = struct.unpack(">I", data[at:at + 4])[0]
        self.assertGreaterEqual(size, 36)
        struct.pack_into(">H", data, at + 16, 2)
        struct.pack_into(">H", data, at + 24, 3)
        # Grow nothing: v2 needs 52 bytes, so this entry is too short and must
        # fall back to its 16-bit field (3), not read past the entry.
        with open(path, "wb") as fh:
            fh.write(bytes(data))
        self.assertEqual(probe_proxy(path).audio_channels, 3)


# ---------------------------------------------------------------------------
# Engine: render_proxies against an order-recording fake Resolve
# ---------------------------------------------------------------------------

class RecordingProject(FakeProject):
    """FakeProject that also records project SetSetting and timeline creation
    order, keeps render jobs, and 'renders' (writes proxies) on StartRendering."""

    def __init__(self, events, name="Proxy_x", write=None, **kw):
        super().__init__(**kw)
        self.events = events
        self.name = name
        self.write = write            # callable(target_dir, paths) simulating Resolve
        self.project_settings = {}
        self.queue = []
        self.pool = RecordingPool(self)
        self.cleared_jobs = 0

    def GetName(self):
        return self.name

    def SetSetting(self, key, value):
        self.events.append(("project", key, value))
        self.project_settings[key] = value
        return True

    def GetMediaPool(self):
        return self.pool

    def AddRenderJob(self):
        job = super().AddRenderJob()
        self.queue.append((self.settings.get("TargetDir"), list(self.pool.last_paths)))
        return job

    def DeleteAllRenderJobs(self):
        self.cleared_jobs += 1
        self.queue = []
        return True

    def StartRendering(self, *a, **kw):
        if self.write:
            for target, paths in self.queue:
                self.write(target, paths)
        return True

    def IsRenderingInProgress(self):
        return False


class RecordingPool:
    def __init__(self, project):
        self.project = project
        self.last_paths = []

    def GetRootFolder(self):
        return SimpleNamespace(GetSubFolderList=lambda: [], GetName=lambda: "root")

    def AddSubFolder(self, root, name):
        return SimpleNamespace(GetName=lambda: name)

    def SetCurrentFolder(self, folder):
        return True

    def ImportMedia(self, paths):
        self.last_paths = list(paths)
        return [_EventItem(self.project.events, os.path.basename(p)) for p in paths]

    def CreateTimelineFromClips(self, name, items):
        events = self.project.events
        events.append(("create_timeline", name))
        return SimpleNamespace(
            SetSetting=lambda k, v: events.append(("timeline", k, v)) or True,
            GetStartFrame=lambda: 0, GetEndFrame=lambda: 100)


class _EventItem(_MappedItem):
    def __init__(self, events, name):
        super().__init__(name, embedded=4)
        self.events = events

    def SetAudioMapping(self, payload):
        self.events.append(("audio_mapping", self.name))
        return super().SetAudioMapping(payload)


class FakePM:
    def __init__(self, current, existing=()):
        self.current = current
        self.existing = dict(existing)   # name -> project
        self.created, self.deleted, self.loaded = [], [], []

    def GetCurrentProject(self):
        return self.current

    def CreateProject(self, name):
        if name in self.existing:
            return None
        self.created.append(name)
        self.current = self.existing[name] = self.current or RecordingProject([], name)
        return self.current

    def LoadProject(self, name):
        self.loaded.append(name)
        proj = self.existing.get(name)
        if proj is not None:
            self.current = proj
        return proj

    def CloseProject(self, p):
        return True

    def DeleteProject(self, name):
        self.deleted.append(name)
        return True

    def SaveProject(self):
        return True


class FakeResolveV2:
    def __init__(self, pm):
        self.pm = pm

    def GetProjectManager(self):
        return self.pm


class EngineCase(unittest.TestCase):
    clips = 3
    fps = 23.976

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_v2_engine_")
        cam = os.path.join(self.root, "20261110", "Videos", "C400")
        fx.make_canon_cinema_card(cam, model="C400", letter="F", xfvc=self.clips)
        self.cards = scan_input_folder(self.root)
        self.card = self.cards[0]
        for c in self.card.clips:
            c.width, c.height, c.fps, c.audio_channels = 3840, 2160, self.fps, 2
            c.duration_sec = 64.0
        self.pdir = derive_proxy_dir(self.card)
        self.events = []

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def stem(self, i):
        return Path(self.card.clips[i].filename).stem

    def project(self, **kw):
        return RecordingProject(self.events, **kw)

    def render(self, proj, prof=None, **kw):
        pm = FakePM(proj)
        specs = kw.pop("specs", None) or build_timeline_specs(self.cards)
        results = render_proxies(FakeResolveV2(pm), specs, self.root, profile=prof, **kw)
        return pm, results


class TimelineOrderTests(EngineCase):

    def test_project_fps_and_size_set_before_timeline(self):
        self.render(self.project())
        create = self.events.index(next(e for e in self.events if e[0] == "create_timeline"))
        before = self.events[:create]
        self.assertIn(("project", "timelineFrameRate", "23.976"), before)
        self.assertIn(("project", "timelineResolutionWidth", "3840"), before)
        self.assertIn(("project", "timelineResolutionHeight", "2160"), before)
        # Timeline-level settings are still applied afterwards.
        after = self.events[create:]
        self.assertIn(("timeline", "useCustomSettings", "1"), after)
        self.assertIn(("timeline", "timelineFrameRate", "23.976"), after)

    def test_audio_mapping_before_timeline_only_when_asked(self):
        self.render(self.project(), profile(audio_channel_mode="mono_tracks"))
        create = self.events.index(next(e for e in self.events if e[0] == "create_timeline"))
        mapped = [i for i, e in enumerate(self.events) if e[0] == "audio_mapping"]
        self.assertEqual(len(mapped), self.clips)
        self.assertTrue(all(i < create for i in mapped))
        self.events.clear()
        self.render(self.project())     # same_as_source: untouched
        self.assertFalse(any(e[0] == "audio_mapping" for e in self.events))

    def test_unsupported_audio_mapping_is_a_result_warning(self):
        # The stock FakeProject's pool items have no SetAudioMapping.
        from tests.test_output_profiles import FakeResolve
        specs = build_timeline_specs(self.cards)
        results = render_proxies(FakeResolve(FakeProject()), specs, self.root,
                                 profile=profile(audio_channel_mode="stereo"))
        self.assertTrue(results[0].success)
        self.assertTrue(any("audio mapping" in w for w in results[0].warnings))

    def test_no_audio_profile_turns_export_audio_off(self):
        proj = self.project()
        _, results = self.render(proj, profile(audio_channel_mode="none"))
        self.assertIs(proj.settings["ExportAudio"], False)
        self.assertFalse(results[0]._export_audio)

    def test_missing_premiere_preset_warns(self):
        class NoPreset(RecordingProject):
            def GetRenderPresetList(self):
                return ["YouTube 1080p"]
        proj = NoPreset(self.events)
        _, results = self.render(proj)
        self.assertIsNone(proj.preset)
        self.assertTrue(results[0].success)
        self.assertTrue(any("Premiere XML" in w for w in results[0].warnings))

    def test_case_insensitive_preset(self):
        class OddPreset(RecordingProject):
            def GetRenderPresetList(self):
                return ["YouTube", "premiere xml export"]
        proj = OddPreset(self.events)
        self.render(proj)
        self.assertEqual(proj.preset, "premiere xml export")


class ProjectModeTests(EngineCase):

    def test_new_mode_creates_timestamped_project(self):
        pm, results = self.render(None)
        self.assertEqual(len(pm.created), 1)
        self.assertTrue(pm.created[0].startswith("Proxy_"))
        self.assertTrue(results and results[0].success)

    def test_reuse_loads_existing_and_clears_old_jobs(self):
        proj = self.project(name="Proxy Transcoder")
        proj.queue = [("/old", ["/old/clip.mov"])]
        pm = FakePM(None, existing={"Proxy Transcoder": proj})
        results = render_proxies(FakeResolveV2(pm), build_timeline_specs(self.cards),
                                 self.root, project_mode="reuse")
        self.assertEqual(pm.loaded, ["Proxy Transcoder"])
        self.assertEqual(pm.created, [])
        self.assertEqual(proj.cleared_jobs, 1)
        self.assertEqual(len(proj.queue), 1)               # only this run's job
        self.assertTrue(results[0].success)

    def test_reuse_creates_when_missing(self):
        pm = FakePM(None)
        render_proxies(FakeResolveV2(pm), build_timeline_specs(self.cards), self.root,
                       project_mode="reuse")
        self.assertEqual(pm.created, ["Proxy Transcoder"])

    def test_reuse_uses_already_open_project(self):
        proj = self.project(name="Proxy Transcoder")
        pm = FakePM(proj)
        render_proxies(FakeResolveV2(pm), build_timeline_specs(self.cards), self.root,
                       project_mode="reuse")
        self.assertEqual((pm.loaded, pm.created), ([], []))

    def test_reuse_project_kept_when_profile_cannot_render(self):
        proj = self.project(name="Proxy Transcoder", codecs={"mov": {"H.264": "H264"}})
        pm = FakePM(None, existing={"Proxy Transcoder": proj})
        with self.assertRaises(op.ProfileError):
            render_proxies(FakeResolveV2(pm), build_timeline_specs(self.cards), self.root,
                           profile=op._BUILTIN_BY_ID["builtin.prores-lt"],
                           project_mode="reuse")
        self.assertEqual(pm.deleted, [])

    def test_bad_project_mode(self):
        with self.assertRaises(ValueError):
            render_proxies(FakeResolveV2(FakePM(None)), [], self.root, project_mode="tidy")


# ---------------------------------------------------------------------------
# Prefix/suffix naming: staging, rename, detection, resume
# ---------------------------------------------------------------------------

SUFFIX = profile(filename_suffix="_Proxy")


class StagingRenderTests(EngineCase):

    def resolve_writes(self, audio=2, broken_stem=None):
        def write(target, paths):
            for p in paths:
                stem = Path(p).stem
                fx.write_proxy_file(target, stem, duration_sec=64.0, audio_channels=audio,
                                    broken="no_moov" if stem == broken_stem else None)
                Path(target, f"{stem}.xml").write_text("<xml/>")
        return write

    def test_renders_into_staging_then_renames_verified_files(self):
        proj = self.project(write=self.resolve_writes())
        _, results = self.render(proj, SUFFIX, auto_render=True)
        r = results[0]
        staging = Path(self.pdir) / engine._staging_dir_name(r.timeline_name, 0, self.card.card_folder)
        self.assertEqual(_real(proj.queue[0][0]), _real(staging))   # Resolve wrote here
        self.assertEqual(_real(r.output_dir), _real(self.pdir))
        self.assertEqual(r.output_clip_count, self.clips)
        self.assertEqual(r.failed_clips, [])
        names = sorted(os.listdir(self.pdir))
        self.assertEqual(names, sorted(f"{self.stem(i)}_Proxy.mov" for i in range(self.clips)))
        self.assertFalse(staging.exists(), "staging folder left behind")
        self.assertGreaterEqual(r.xml_files_cleaned, self.clips)
        self.assertEqual(r.warnings, [])

    def test_failed_clip_is_reported_and_not_renamed(self):
        bad = self.stem(1)
        proj = self.project(write=self.resolve_writes(broken_stem=bad))
        _, results = self.render(proj, SUFFIX, auto_render=True)
        r = results[0]
        self.assertEqual(r.output_clip_count, self.clips - 1)
        self.assertEqual(len(r.failed_clips), 1)
        self.assertIn("movie index", r.failed_clips[0])
        self.assertFalse(os.path.exists(os.path.join(self.pdir, f"{bad}_Proxy.mov")))
        self.assertFalse(Path(self.pdir, engine._staging_dir_name(
            r.timeline_name, 0, self.card.card_folder)).exists())

    def test_stale_staging_files_are_cleared_before_render(self):
        spec = build_timeline_specs(self.cards)[0]
        staging = Path(self.pdir) / engine._staging_dir_name(spec.timeline_name, 0, spec.card_folder)
        stale = fx.write_proxy_file(str(staging), self.stem(0), broken="no_moov")
        proj = self.project()   # nothing written by this "render"
        self.render(proj, SUFFIX)
        self.assertFalse(os.path.exists(stale))

    def test_no_staging_without_prefix_or_suffix(self):
        proj = self.project(write=self.resolve_writes())
        _, results = self.render(proj, auto_render=True)
        self.assertEqual(_real(proj.queue[0][0]), _real(self.pdir))
        self.assertIsNone(results[0]._staging_dir)
        self.assertEqual(results[0].output_clip_count, self.clips)

    def test_silent_audio_drop_is_flagged(self):
        proj = self.project(write=self.resolve_writes(audio=0))
        _, results = self.render(proj, auto_render=True)
        warns = results[0].warnings
        self.assertEqual(len(warns), 1, warns)
        self.assertIn(f"{self.clips} proxies have no audio track", warns[0])
        self.assertEqual(results[0].output_clip_count, self.clips)   # still verified

    def test_no_audio_warning_when_audio_off_or_source_silent(self):
        proj = self.project(write=self.resolve_writes(audio=0))
        _, results = self.render(proj, profile(audio_channel_mode="none"), auto_render=True)
        self.assertEqual(results[0].warnings, [])
        self.events.clear()
        shutil.rmtree(self.pdir)
        for c in self.card.clips:
            c.audio_channels = 0
        proj = self.project(write=self.resolve_writes(audio=0))
        _, results = self.render(proj, auto_render=True)
        self.assertEqual(results[0].warnings, [])


class SuffixDetectionTests(EngineCase):

    def suffixed(self, i, **kw):
        kw.setdefault("duration_sec", 64.0)
        return fx.write_proxy_file(self.pdir, f"{self.stem(i)}_Proxy", **kw)

    def test_suffixed_proxies_found_only_with_profile(self):
        for i in range(self.clips):
            self.suffixed(i)
        engine._detect_existing_proxies(self.cards, Path(self.root))
        self.assertEqual(self.card.proxy_status, "none")
        engine._detect_existing_proxies(self.cards, Path(self.root), profile=SUFFIX)
        self.assertEqual(self.card.proxy_status, "complete")

    def test_plain_proxies_still_count_with_suffix_profile(self):
        for i in range(self.clips):
            fx.write_proxy_file(self.pdir, self.stem(i), duration_sec=64.0)
        engine._detect_existing_proxies(self.cards, Path(self.root), profile=SUFFIX)
        self.assertEqual(self.card.proxy_status, "complete")

    def test_prepare_render_resumes_and_replaces_bad_suffixed(self):
        good = self.suffixed(0)
        bad = self.suffixed(1, broken="truncated")
        plan = prepare_render(self.cards, self.root, profile=SUFFIX)
        self.assertEqual(plan.clips_already_done, 1)
        self.assertEqual(plan.unusable_removed, 1)
        self.assertTrue(os.path.exists(good))
        self.assertFalse(os.path.exists(bad))
        rendered = {Path(c.filename).stem for s in plan.specs for c in s.clips}
        self.assertEqual(rendered, {self.stem(1), self.stem(2)})

    def test_preflight_threads_profile(self):
        for i in range(self.clips):
            self.suffixed(i)
        out = os.path.join(self.root, "out")
        os.makedirs(out)
        pf = run_preflight_checks(self.cards, out, self.root, 0, profile=SUFFIX)
        self.assertEqual((pf.clips_to_render, pf.clips_proxied), (0, self.clips))
        pf = run_preflight_checks(self.cards, out, self.root, 0, profile=op.default_profile())
        self.assertEqual(pf.clips_to_render, self.clips)

    def test_remove_unusable_scoped_to_profile_names(self):
        bad = self.suffixed(0, broken="no_moov")
        other = fx.write_proxy_file(self.pdir, "SOMETHING_ELSE_Proxy", broken="no_moov")
        engine._detect_existing_proxies(self.cards, Path(self.root), profile=SUFFIX)
        self.assertEqual(self.card.clips[0].proxy_state, "bad")
        self.assertEqual(engine.remove_unusable_proxies(self.card, SUFFIX), 1)
        self.assertFalse(os.path.exists(bad))
        self.assertTrue(os.path.exists(other), "deleted a file that isn't this card's")

    def test_acceptable_stems(self):
        clip = self.card.clips[0]
        base = engine._acceptable_proxy_stems(clip)
        with_profile = engine._acceptable_proxy_stems(
            clip, profile(filename_prefix="PX_", filename_suffix="_Proxy"))
        self.assertTrue(base < with_profile)
        self.assertIn(f"PX_{self.stem(0)}_Proxy", with_profile)
        self.assertEqual(engine._acceptable_proxy_stems(clip, op.default_profile()), base)


# ---------------------------------------------------------------------------
# read_clip_properties: the user's project comes back
# ---------------------------------------------------------------------------

class _ScanItem:
    def __init__(self, path):
        self.path = path

    def GetName(self):
        return os.path.basename(self.path)

    def GetClipProperty(self):
        return {"File Path": self.path, "Resolution": "3840x2160", "FPS": "25",
                "Audio Ch": "4", "Frames": "250"}


class ReadClipPropertiesTests(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_v2_rcp_")
        fx.make_canon_cinema_card(self.root, model="C400", letter="F", xfvc=2)
        self.cards = scan_input_folder(self.root)
        self.clips = self.cards[0].clips

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def resolve(self, current, import_ok=True):
        temp = SimpleNamespace(GetMediaPool=lambda: SimpleNamespace(
            GetRootFolder=lambda: "root", SetCurrentFolder=lambda f: True,
            ImportMedia=lambda paths: [_ScanItem(p) for p in paths] if import_ok else [],
            DeleteClips=lambda items: True))
        pm = FakePM(current)
        pm.CreateProject = lambda name: pm.created.append(name) or temp
        pm.existing["My Edit"] = current
        return FakeResolveV2(pm), pm

    def test_reopens_previous_project(self):
        resolve, pm = self.resolve(SimpleNamespace(GetName=lambda: "My Edit"))
        engine.read_clip_properties(resolve, self.clips)
        self.assertEqual(pm.loaded, ["My Edit"])
        self.assertEqual(pm.deleted, pm.created)
        self.assertEqual(self.clips[0].audio_channels, 4)
        self.assertAlmostEqual(self.clips[0].duration_sec, 10.0)

    def test_reopens_even_when_nothing_imports(self):
        resolve, pm = self.resolve(SimpleNamespace(GetName=lambda: "My Edit"), import_ok=False)
        engine.read_clip_properties(resolve, self.clips)
        self.assertEqual(pm.loaded, ["My Edit"])

    def test_no_previous_project_loads_nothing(self):
        resolve, pm = self.resolve(None)
        engine.read_clip_properties(resolve, self.clips)
        self.assertEqual(pm.loaded, [])


# ---------------------------------------------------------------------------
# Phase 3: force_rerender staging (C2), empty-timeline frame rate (H2)
# ---------------------------------------------------------------------------

class ForceRerenderTests(EngineCase):
    """C2: a force re-render renders through staging, so a failed run leaves
    the old proxies byte-for-byte intact and reports failure, and a good run
    atomically replaces them."""

    OLD = 1_500_000_000   # 2017: clearly "the old proxy"

    def setUp(self):
        super().setUp()
        self.old = []
        for i in range(self.clips):
            path = fx.write_proxy_file(self.pdir, self.stem(i), duration_sec=64.0)
            os.utime(path, (self.OLD, self.OLD))
            self.old.append((path, Path(path).read_bytes()))

    def writes(self, audio=2):
        def write(target, paths):
            for p in paths:
                fx.write_proxy_file(target, Path(p).stem, duration_sec=64.0,
                                    audio_channels=audio)
                Path(target, f"{Path(p).stem}.xml").write_text("<xml/>")
        return write

    def test_failed_force_rerender_keeps_old_proxies(self):
        proj = self.project()   # Resolve writes nothing
        _, results = self.render(proj, auto_render=True, force_rerender=True)
        r = results[0]
        staging = Path(self.pdir) / engine._staging_dir_name(r.timeline_name, 0, self.card.card_folder)
        self.assertEqual(_real(proj.queue[0][0]), _real(staging), "force didn't stage")
        for path, data in self.old:
            self.assertEqual(Path(path).read_bytes(), data, f"{path} was touched")
        self.assertEqual(r.output_clip_count, 0, "an old proxy passed as new output")
        self.assertEqual(len(r.failed_clips), self.clips)
        self.assertFalse(r.success)
        self.assertIn("No proxy passed verification", r.error)
        self.assertFalse(staging.exists())

    def test_partial_failure_keeps_that_clips_old_proxy(self):
        bad = self.stem(1)

        def write(target, paths):
            for p in paths:
                if Path(p).stem != bad:
                    fx.write_proxy_file(target, Path(p).stem, duration_sec=64.0,
                                        audio_channels=2)
        proj = self.project(write=write)
        _, results = self.render(proj, auto_render=True, force_rerender=True)
        r = results[0]
        self.assertEqual(r.output_clip_count, self.clips - 1)
        self.assertEqual(len(r.failed_clips), 1)
        self.assertIn(bad, r.failed_clips[0])
        self.assertEqual(Path(self.old[1][0]).read_bytes(), self.old[1][1])

    def test_successful_force_rerender_replaces_atomically(self):
        proj = self.project(write=self.writes())
        _, results = self.render(proj, auto_render=True, force_rerender=True)
        r = results[0]
        self.assertTrue(r.success)
        self.assertEqual(r.output_clip_count, self.clips)
        self.assertEqual(r.failed_clips, [])
        self.assertEqual(sorted(os.listdir(self.pdir)),
                         sorted(f"{self.stem(i)}.mov" for i in range(self.clips)))
        for path, _data in self.old:
            self.assertGreater(os.stat(path).st_mtime, self.OLD + 1, f"{path} not replaced")
            self.assertEqual(probe_proxy(Path(path)).audio_tracks, 1)

    def test_unstaged_force_rejects_files_older_than_render_start(self):
        import time
        r = engine.RenderResult(
            timeline_name="t", card_id="F", camera_label="C400", output_dir=self.pdir,
            source_clip_count=self.clips, success=True,
            _expected_clips=list(self.card.clips), _output_extensions=frozenset({".mov"}),
            _force_rerender=True, _render_started_at=time.time())
        r = engine._post_render_cleanup(r)
        self.assertEqual(r.output_clip_count, 0)
        self.assertTrue(all("predates this render" in f for f in r.failed_clips), r.failed_clips)
        for path, data in self.old:
            self.assertEqual(Path(path).read_bytes(), data)

    def test_bridge_passes_force_rerender_to_render_proxies(self):
        src = BRIDGE.read_text()
        call = src[src.index("results = render_proxies("):]
        call = call[:call.index("\n        )\n")]
        self.assertIn("force_rerender=force_rerender", call)


class _Timeline:
    """Timeline fake: records settings; may refuse/lock the frame rate."""

    def __init__(self, events, name, lock_fps=None, report_fps=True):
        self.events, self.name = events, name
        self.lock_fps = lock_fps
        self.report_fps = report_fps
        self.settings = {}
        self.items = 0

    def SetSetting(self, key, value):
        self.events.append(("timeline", key, value))
        if key == "timelineFrameRate" and (self.lock_fps or self.items):
            return False      # locked (or no longer empty)
        self.settings[key] = value
        return True

    def GetSetting(self, key):
        if not self.report_fps:
            return ""
        if key == "timelineFrameRate":
            return self.lock_fps or self.settings.get(key, "")
        return self.settings.get(key, "")

    def GetStartFrame(self):
        return 0

    def GetEndFrame(self):
        return 100


class EmptyTimelinePool(RecordingPool):
    def __init__(self, project, lock_fps=None, report_fps=True, empty_ok=True):
        super().__init__(project)
        self.lock_fps, self.report_fps, self.empty_ok = lock_fps, report_fps, empty_ok
        self.timelines = []

    def CreateEmptyTimeline(self, name):
        self.project.events.append(("create_empty", name))
        if not self.empty_ok:
            return None
        tl = _Timeline(self.project.events, name, self.lock_fps, self.report_fps)
        self.timelines.append(tl)
        return tl

    def AppendToTimeline(self, items):
        self.project.events.append(("append", len(items)))
        current = self.project.current_timeline
        current.items += len(items)
        return [object()] * len(items)


class EmptyTimelineProject(RecordingProject):
    def __init__(self, events, lock_project_fps_after_first=False, **pool_kw):
        super().__init__(events)
        self.pool = EmptyTimelinePool(self, **pool_kw)
        self.current_timeline = None
        self.lock_after_first = lock_project_fps_after_first

    def SetCurrentTimeline(self, tl):
        self.events.append(("set_current", getattr(tl, "name", "?")))
        self.current_timeline = tl
        return True

    def SetSetting(self, key, value):
        if key == "timelineFrameRate" and self.lock_after_first and self.pool.timelines:
            self.events.append(("project_refused", key, value))
            return False
        return super().SetSetting(key, value)


class EmptyTimelineTests(EngineCase):
    """H2: frame rate is set on an EMPTY timeline before clips are appended,
    a multi-rate run gets each timeline at its own rate, and a timeline that
    Resolve keeps at another rate is never queued."""

    def test_settings_before_append(self):
        proj = EmptyTimelineProject(self.events)
        _, results = self.render(proj)
        self.assertTrue(results[0].success)
        kinds = [e[0] for e in self.events]
        self.assertNotIn("create_timeline", kinds)   # no CreateTimelineFromClips
        i_create = kinds.index("create_empty")
        i_fps = self.events.index(("timeline", "timelineFrameRate", "23.976"))
        i_current = kinds.index("set_current")
        i_append = kinds.index("append")
        self.assertLess(i_create, i_fps)
        self.assertLess(i_fps, i_current)
        self.assertLess(i_current, i_append)
        # Project-level settings still go first (defense in depth).
        self.assertLess(self.events.index(("project", "timelineFrameRate", "23.976")), i_create)
        self.assertEqual(proj.pool.timelines[0].settings["timelineResolutionWidth"], "3840")

    def test_multi_fps_specs(self):
        for c in self.card.clips[1:]:
            c.fps = 59.94
        proj = EmptyTimelineProject(self.events, lock_project_fps_after_first=True)
        _, results = self.render(proj)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.success for r in results), [r.error for r in results])
        rates = sorted(tl.settings["timelineFrameRate"] for tl in proj.pool.timelines)
        self.assertEqual(rates, ["23.976", "59.94"])
        self.assertIn(("project_refused", "timelineFrameRate", "59.94"), self.events)
        self.assertEqual(proj.jobs, 2)

    def test_locked_mismatched_fps_is_not_queued(self):
        proj = EmptyTimelineProject(self.events, lock_fps="24")
        _, results = self.render(proj)
        r = results[0]
        self.assertFalse(r.success)
        self.assertIn("not queued", r.error)
        self.assertIn("24 fps", r.error)
        self.assertEqual(proj.jobs, 0)

    def test_unreported_fps_still_queues(self):
        proj = EmptyTimelineProject(self.events, report_fps=False)
        _, results = self.render(proj)
        self.assertTrue(results[0].success)

    def test_falls_back_when_empty_timeline_refused(self):
        proj = EmptyTimelineProject(self.events, empty_ok=False)
        _, results = self.render(proj)
        self.assertTrue(results[0].success)
        kinds = [e[0] for e in self.events]
        self.assertEqual(kinds.count("create_empty"), 2)    # name, then suffixed
        self.assertIn("create_timeline", kinds)
        self.assertNotIn("append", kinds)

    def test_set_setting_prefers_set_settings(self):
        calls = []
        both = SimpleNamespace(SetSettings=lambda d: calls.append(("many", d)) or True,
                               SetSetting=lambda k, v: calls.append(("one", k, v)) or True)
        self.assertTrue(engine._set_setting(both, "timelineFrameRate", "25"))
        self.assertEqual(calls, [("many", {"timelineFrameRate": "25"})])
        calls.clear()
        refusing = SimpleNamespace(SetSettings=lambda d: calls.append("many") or False,
                                   SetSetting=lambda k, v: calls.append("one") or True)
        self.assertTrue(engine._set_setting(refusing, "x", "1"))
        self.assertEqual(calls, ["many", "one"])
        self.assertFalse(engine._set_setting(SimpleNamespace(), "x", "1"))

    def test_read_timeline_fps(self):
        f = engine._read_timeline_fps
        self.assertEqual(f(SimpleNamespace(GetSetting=lambda k: "29.97 DF")), 29.97)
        self.assertEqual(f(SimpleNamespace(GetSetting=lambda k: 25)), 25.0)
        self.assertIsNone(f(SimpleNamespace(GetSetting=lambda k: "")))
        self.assertIsNone(f(SimpleNamespace()))


# ---------------------------------------------------------------------------
# Bridge
# ---------------------------------------------------------------------------

class BridgeLogTests(unittest.TestCase):

    def test_log_path_and_rpc(self):
        home = tempfile.mkdtemp(prefix="ptx_v2_home_")
        try:
            env = dict(os.environ, HOME=home)
            reqs = "\n".join(json.dumps(r) for r in (
                {"id": 1, "method": "get_log_path", "params": {}},
                {"id": 2, "method": "ping", "params": {}})) + "\n"
            out = subprocess.run([sys.executable, str(BRIDGE)], input=reqs, env=env,
                                 capture_output=True, text=True, timeout=60).stdout
            replies = {r["id"]: r for r in map(json.loads, out.strip().splitlines())}
            want = os.path.join(home, "Library", "Logs", "ProxyTranscoder", "bridge.log")
            self.assertEqual(replies[1]["result"], {"path": want})
            self.assertEqual(replies[2]["result"], "pong")
            self.assertTrue(os.path.isfile(want))
            self.assertFalse(os.path.exists(os.path.join(home, "Desktop")))
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def test_bridge_threads_profile_into_prepare_render(self):
        src = BRIDGE.read_text()
        # The call may grow more keyword args (selected_sources, force_rerender);
        # what matters is that the profile reaches prepare_render.
        call = src[src.index("proxy_mod.prepare_render(cards, source_path, output_mode, output_base,"):]
        call = call[:call.index(")\n")]
        self.assertIn("profile=profile", call)
        self.assertIn("profile=profile", src[src.index("def _profile_check_and_estimate"):])



# ===========================================================================
# Overnight Phase A: ch1_2_mono audio, viewing LUTs, pad scaling, proxy fps
# verification, sidecar XML metadata
# ===========================================================================

from media_probe import parse_sony_fps, probe_sidecar_metadata, sony_codec_label  # noqa: E402
from proxy_verify import fps_matches  # noqa: E402


class Ch12MonoAudioTests(unittest.TestCase):

    def test_schema_accepts_new_mode_and_keeps_old_ones(self):
        for mode in ("same_as_source", "mono_tracks", "ch1_2_mono", "stereo", "none"):
            self.assertEqual(profile(audio_channel_mode=mode).audio_channel_mode, mode)
        with self.assertRaises(op.ProfileError):
            profile(audio_channel_mode="ch1_4_mono")

    def test_build_mapping(self):
        m = op.build_audio_mapping("ch1_2_mono", 8)
        self.assertEqual(m, {"track_mapping": {
            "1": {"channel_idx": [1], "mute": False, "type": "mono"},
            "2": {"channel_idx": [2], "mute": False, "type": "mono"}}})
        self.assertEqual(op.build_audio_mapping("ch1_2_mono", 1), {"track_mapping": {
            "1": {"channel_idx": [1], "mute": False, "type": "mono"}}})
        self.assertIsNone(op.build_audio_mapping("ch1_2_mono", 0))
        json.dumps(op.build_audio_mapping("ch1_2_mono", 4))

    def test_apply_audio_mapping(self):
        items = [_MappedItem("a.mxf", embedded=8), _MappedItem("b.mxf", embedded=1)]
        self.assertEqual(engine._apply_audio_mapping(items, "ch1_2_mono", 4), [])
        self.assertEqual(sorted(items[0].mapping["track_mapping"]), ["1", "2"])
        self.assertEqual(sorted(items[1].mapping["track_mapping"]), ["1"])
        warns = engine._apply_audio_mapping([SimpleNamespace()], "ch1_2_mono", 4)
        self.assertIn("ch 1-2 mono tracks", warns[0])

    def test_describe_and_estimate(self):
        p = profile(audio_channel_mode="ch1_2_mono", audio_codec="lpcm")
        self.assertIn("ch 1-2 mono", op.describe(p))
        clip8 = SimpleNamespace(duration_sec=60, width=1920, height=1080, fps=24,
                                audio_channels=8)
        clip2 = SimpleNamespace(duration_sec=60, width=1920, height=1080, fps=24,
                                audio_channels=2)
        clip1 = SimpleNamespace(duration_sec=60, width=1920, height=1080, fps=24,
                                audio_channels=1)
        self.assertAlmostEqual(op.estimate_output_gb(p, [clip8]),
                               op.estimate_output_gb(p, [clip2]))
        self.assertLess(op.estimate_output_gb(p, [clip1]), op.estimate_output_gb(p, [clip2]))
        self.assertLess(op.estimate_output_gb(p, [clip8]),
                        op.estimate_output_gb(profile(audio_codec="lpcm"), [clip8]))


class LutSchemaTests(unittest.TestCase):

    def test_defaults_and_old_profiles_load(self):
        p = profile()
        self.assertEqual((p.lut_mode, p.lut_path, p.scale_mode), ("none", "", "fit"))
        self.assertFalse(p.applies_lut)
        # An old saved profile (no v3 keys) still loads unchanged.
        self.assertEqual(op.normalize_profile(dict(
            id="user.old", name="Old", format="mov", codec="H264",
            audio_channel_mode="stereo")).lut_mode, "none")

    def test_custom_path_validation(self):
        p = profile(lut_mode="custom", lut_path="/Luts/Show Rec709.cube")
        self.assertEqual(p.lut_path, "/Luts/Show Rec709.cube")
        for ext in (".3dl", ".ILUT", ".olut"):
            profile(lut_mode="custom", lut_path=f"/l/x{ext}")
        for bad in ("", None, "/l/x.png", "/l/x\x00.cube", "/l/\nx.cube",
                    "/" + "a" * 520 + ".cube"):
            with self.subTest(bad=bad), self.assertRaises(op.ProfileError):
                profile(lut_mode="custom", lut_path=bad)
        with self.assertRaises(op.ProfileError):
            profile(lut_mode="burn")

    def test_path_reset_unless_custom(self):
        self.assertEqual(profile(lut_mode="sidecar", lut_path="/l/x.cube").lut_path, "")
        self.assertEqual(profile(lut_mode="none", lut_path="/l/x.cube").lut_path, "")

    def test_describe(self):
        self.assertIn("Sidecar LUT", op.describe(profile(lut_mode="sidecar")))
        self.assertIn("LUT: Show.cube",
                      op.describe(profile(lut_mode="custom", lut_path="/a/b/Show.cube")))
        self.assertNotIn("LUT", op.describe(profile()))

    def test_round_trip_through_save(self):
        tmp = tempfile.mkdtemp(prefix="ptx_lut_save_")
        try:
            path = Path(tmp) / "profiles.json"
            raw = dict(id="user.lut", name="LUT", format="mov", codec="H264",
                       lut_mode="custom", lut_path="/l/a.cube", scale_mode="pad",
                       resolution="fit_1080p")
            op.save_profiles([raw], "user.lut", path=path)
            loaded = op.profile_from_param("user.lut", path=path)
            self.assertEqual((loaded.lut_mode, loaded.lut_path, loaded.scale_mode),
                             ("custom", "/l/a.cube", "pad"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class FindSidecarLutTests(unittest.TestCase):

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="ptx_lut_"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_venice_layout(self):
        clip = self.d / "A999C001_220101FH.mxf"
        clip.write_bytes(b"x")
        (self.d / "A999C001_220101FHL01.cube").write_text("LUT_3D_SIZE 2\n")
        (self.d / "A999C001_220101FHM01.xml").write_text("<x/>")
        self.assertEqual(op.find_sidecar_lut(clip).name, "A999C001_220101FHL01.cube")

    def test_case_insensitive_deterministic_and_none(self):
        clip = self.d / "a001c002.MXF"
        clip.write_bytes(b"x")
        self.assertIsNone(op.find_sidecar_lut(clip))
        (self.d / "A001C002L02.CUBE").write_text("x")
        (self.d / "A001C002L01.cube").write_text("x")
        (self.d / "A001C003L01.cube").write_text("x")   # another clip's
        self.assertEqual(op.find_sidecar_lut(clip).name, "A001C002L01.cube")
        self.assertIsNone(op.find_sidecar_lut(self.d / "missing" / "x.mxf"))


class _GraphItem:
    """Timeline item fake: media pool path + node graph SetLUT."""

    def __init__(self, path, graph_ok=True, legacy_ok=None, no_graph=False):
        self.path, self.graph_ok, self.legacy_ok = path, graph_ok, legacy_ok
        self.no_graph = no_graph
        self.graph_luts, self.legacy_luts = [], []

    def GetName(self):
        return os.path.basename(self.path)

    def GetMediaPoolItem(self):
        return SimpleNamespace(GetClipProperty=lambda k: self.path if k == "File Path" else "")

    def GetNodeGraph(self, layerIdx=None):
        if self.no_graph:
            return None
        item = self

        class _G:
            def SetLUT(self, node, lut):
                item.graph_luts.append((node, lut))
                return item.graph_ok
        return _G()

    def SetLUT(self, node, lut):
        self.legacy_luts.append((node, lut))
        return bool(self.legacy_ok)


class _LutTimeline:
    def __init__(self, items, settings_ok=True):
        self.items, self.settings, self.settings_ok = items, {}, settings_ok

    def GetItemListInTrack(self, kind, index):
        return list(self.items) if (kind, index) == ("video", 1) else []

    def SetSetting(self, key, value):
        if not self.settings_ok:
            return False
        self.settings[key] = value
        return True


class ApplyLutTests(unittest.TestCase):

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="ptx_applylut_"))
        self.lutroot = Path(tempfile.mkdtemp(prefix="ptx_lutroot_"))
        self._old_env = os.environ.get("PROXY_TRANSCODER_LUT_DIR")
        os.environ["PROXY_TRANSCODER_LUT_DIR"] = str(self.lutroot)
        self.refreshed = 0

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("PROXY_TRANSCODER_LUT_DIR", None)
        else:
            os.environ["PROXY_TRANSCODER_LUT_DIR"] = self._old_env
        shutil.rmtree(self.d, ignore_errors=True)
        shutil.rmtree(self.lutroot, ignore_errors=True)

    def staged(self, ref):
        """The staged copy a relative SetLUT ref points at."""
        self.assertFalse(os.path.isabs(ref), ref)
        self.assertTrue(ref.startswith("_ProxyTranscoder/"), ref)
        return self.lutroot / ref

    def project(self):
        def refresh():
            self.refreshed += 1
            return True
        return SimpleNamespace(RefreshLUTList=refresh)

    def clip(self, stem, lut=True):
        p = self.d / f"{stem}.mxf"
        p.write_bytes(b"x")
        if lut:
            (self.d / f"{stem}L01.cube").write_text("x")
        return str(p)

    def test_none_does_nothing(self):
        item = _GraphItem(self.clip("A"))
        self.assertEqual(engine._apply_luts(self.project(), _LutTimeline([item]), profile()), [])
        self.assertEqual(item.graph_luts, [])
        self.assertEqual(self.refreshed, 0)

    def test_sidecar_applies_per_clip_and_warns_for_missing(self):
        a, b = _GraphItem(self.clip("A001")), _GraphItem(self.clip("A002", lut=False))
        warns = engine._apply_luts(self.project(), _LutTimeline([a, b]),
                                   profile(lut_mode="sidecar"))
        self.assertEqual(self.refreshed, 1)
        self.assertEqual(len(a.graph_luts), 1)
        self.assertEqual(a.graph_luts[0][0], 1)
        staged = self.staged(a.graph_luts[0][1])
        self.assertTrue(staged.is_file())
        self.assertTrue(staged.name.endswith("_A001L01.cube"))
        self.assertEqual(b.graph_luts, [])
        self.assertEqual(len(warns), 1)
        self.assertIn("No sidecar .cube LUT beside A002.mxf", warns[0])

    def test_custom_applies_same_file_everywhere(self):
        lut = self.d / "Show.cube"
        lut.write_text("x")
        items = [_GraphItem(self.clip("A", lut=False)), _GraphItem(self.clip("B", lut=False))]
        warns = engine._apply_luts(self.project(), _LutTimeline(items),
                                   profile(lut_mode="custom", lut_path=str(lut)))
        self.assertEqual(warns, [])
        refs = {i.graph_luts[0][1] for i in items}
        self.assertEqual(len(refs), 1)          # one staged copy, deduplicated
        self.assertTrue(self.staged(refs.pop()).name.endswith("_Show.cube"))
        self.assertEqual(self.refreshed, 1)

    def test_custom_missing_file_is_a_warning(self):
        item = _GraphItem(self.clip("A"))
        warns = engine._apply_luts(self.project(), _LutTimeline([item]),
                                   profile(lut_mode="custom", lut_path="/nope/x.cube"))
        self.assertIn("wasn't found", warns[0])
        self.assertEqual(item.graph_luts, [])

    def test_graph_refused_falls_back_to_legacy_then_warns(self):
        fallback = _GraphItem(self.clip("A"), graph_ok=False, legacy_ok=True)
        refused = _GraphItem(self.clip("B"), graph_ok=False, legacy_ok=False)
        no_graph = _GraphItem(self.clip("C"), no_graph=True, legacy_ok=True)
        warns = engine._apply_luts(self.project(), _LutTimeline([fallback, refused, no_graph]),
                                   profile(lut_mode="sidecar"))
        self.assertEqual(len(fallback.legacy_luts), 1)
        self.assertEqual(len(no_graph.legacy_luts), 1)
        self.assertEqual(len(warns), 1)
        self.assertIn("Resolve refused the LUT for B.mxf", warns[0])

    def test_unreadable_timeline_is_a_warning(self):
        tl = SimpleNamespace(GetItemListInTrack=lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
        warns = engine._apply_luts(SimpleNamespace(), tl, profile(lut_mode="sidecar"))
        self.assertIn("rendered without a LUT", warns[0])


class ScaleModeTests(unittest.TestCase):

    def test_schema(self):
        self.assertEqual(profile().scale_mode, "fit")
        self.assertEqual(profile(scale_mode="pad").scale_mode, "pad")
        with self.assertRaises(op.ProfileError):
            profile(scale_mode="crop")

    def test_fit_keeps_aspect(self):
        p = profile(resolution="fit_1080p")
        self.assertEqual(op.output_dimensions(p, 8640, 5760), (1620, 1080))

    def test_pad_is_exact_box(self):
        p = profile(resolution="fit_1080p", scale_mode="pad")
        self.assertTrue(p.pads_to_box)
        self.assertEqual(op.output_dimensions(p, 8640, 5760), (1920, 1080))
        self.assertEqual(op.output_dimensions(p, 4096, 2160), (1920, 1080))
        self.assertEqual(op.output_dimensions(
            profile(resolution="fit_720p", scale_mode="pad"), 3840, 2160), (1280, 720))
        self.assertEqual(op.output_dimensions(
            profile(resolution="custom", max_width=2048, max_height=858, scale_mode="pad"),
            3840, 2160), (2048, 858))
        # Never upscales a source already inside the box.
        self.assertEqual(op.output_dimensions(p, 1280, 720), (1280, 720))

    def test_pad_is_fit_where_it_cannot_apply(self):
        for kw in (dict(resolution="source"), dict(resolution="half"),
                   dict(resolution="quarter"),
                   dict(resolution="custom", max_width=1920)):
            pad = profile(scale_mode="pad", **kw)
            fit = profile(scale_mode="fit", **kw)
            self.assertFalse(pad.pads_to_box)
            self.assertEqual(op.output_dimensions(pad, 8640, 5760),
                             op.output_dimensions(fit, 8640, 5760))

    def test_describe(self):
        self.assertIn("pad 1080p", op.describe(profile(resolution="fit_1080p", scale_mode="pad")))
        self.assertIn("fit 1080p", op.describe(profile(resolution="fit_1080p")))
        self.assertIn("pad 2048x858", op.describe(profile(
            resolution="custom", max_width=2048, max_height=858, scale_mode="pad")))

    def test_apply_pad_scaling(self):
        tl = _LutTimeline([])
        self.assertEqual(engine._apply_pad_scaling(tl, 1920, 1080, 8640, 5760), [])
        self.assertEqual(tl.settings, {
            "timelineOutputResMatchTimelineRes": "0",
            "timelineOutputResolutionWidth": "1920",
            "timelineOutputResolutionHeight": "1080",
            "timelineInputResMismatchBehavior": "scaleToFit",
            "timelineOutputResMismatchBehavior": "scaleToFit"})
        # Same aspect (16:9 into 1080p): nothing set.
        tl2 = _LutTimeline([])
        engine._apply_pad_scaling(tl2, 1920, 1080, 3840, 2160)
        self.assertEqual(tl2.settings, {})
        # Timeline refuses -> warning (the project is never touched).
        warns = engine._apply_pad_scaling(_LutTimeline([], settings_ok=False),
                                          1920, 1080, 8640, 5760)
        self.assertIn("scale entire image to fit", warns[0])


class _LutRenderTimeline(_Timeline):
    def __init__(self, events, name):
        super().__init__(events, name)
        self.track = []

    def GetItemListInTrack(self, kind, index):
        return list(self.track)


class _LutRenderPool(EmptyTimelinePool):
    def CreateEmptyTimeline(self, name):
        self.project.events.append(("create_empty", name))
        tl = _LutRenderTimeline(self.project.events, name)
        self.timelines.append(tl)
        return tl

    def AppendToTimeline(self, items):
        tl = self.project.current_timeline
        tl.track = [_GraphItem(p) for p in self.last_paths]
        return super().AppendToTimeline(items)


class _LutRenderProject(EmptyTimelineProject):
    def __init__(self, events):
        super().__init__(events)
        self.pool = _LutRenderPool(self)
        self.lut_refreshes = 0

    def RefreshLUTList(self):
        self.lut_refreshes += 1
        return True


class LutAndPadRenderTests(EngineCase):
    """render_proxies applies the LUT / pad scaling before queueing."""

    def test_sidecar_lut_render(self):
        first = Path(self.card.clips[0].path)
        lut = first.with_name(first.stem + "L01.cube")
        lut.write_text("x")
        proj = _LutRenderProject(self.events)
        _, results = self.render(proj, profile(lut_mode="sidecar"))
        r = results[0]
        self.assertTrue(r.success, r.error)
        self.assertEqual(proj.lut_refreshes, 1)
        track = proj.pool.timelines[0].track
        self.assertEqual(len(track[0].graph_luts), 1)
        ref = track[0].graph_luts[0][1]
        self.assertTrue(ref.startswith("_ProxyTranscoder/"), ref)
        self.assertTrue(ref.endswith("_" + lut.name), ref)
        self.assertTrue(all(i.graph_luts == [] for i in track[1:]))
        self.assertTrue(any("No sidecar .cube LUT" in w for w in r.warnings), r.warnings)

    def test_pad_render_sets_scaling_and_box(self):
        proj = _LutRenderProject(self.events)
        for c in self.card.clips:
            c.width, c.height = 8640, 5760
        _, results = self.render(proj, profile(resolution="fit_1080p", scale_mode="pad"))
        self.assertTrue(results[0].success, results[0].error)
        self.assertEqual(proj.pool.timelines[0].settings["timelineOutputResMismatchBehavior"],
                         "scaleToFit")
        self.assertEqual((proj.settings["FormatWidth"], proj.settings["FormatHeight"]),
                         (1920, 1080))

    def test_default_profile_touches_neither(self):
        proj = _LutRenderProject(self.events)
        _, results = self.render(proj)
        self.assertTrue(results[0].success)
        self.assertEqual(proj.lut_refreshes, 0)
        self.assertNotIn("timelineOutputResMismatchBehavior", proj.pool.timelines[0].settings)


class ProxyFpsTests(unittest.TestCase):

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ptx_fps_")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_probe_reads_fps(self):
        for fps in (23.976, 24.0, 25.0, 29.97, 59.94):
            with self.subTest(fps=fps):
                path = fx.write_proxy_file(self.d, "A", fps=fps)
                self.assertEqual(probe_proxy(path).fps, fps)
        self.assertIsNone(probe_proxy(fx.write_proxy_file(self.d, "B")).fps)
        self.assertIsNone(probe_proxy(fx.write_proxy_file(self.d, "C", ext=".mxf")).fps)

    def test_fps_matches(self):
        self.assertFalse(fps_matches(24.0, 23.976))
        self.assertFalse(fps_matches(23.976, 24.0))
        self.assertFalse(fps_matches(29.97, 30.0))
        self.assertTrue(fps_matches(23.976, 23.98))
        self.assertTrue(fps_matches(23.976, 24000 / 1001))
        self.assertTrue(fps_matches(None, 24.0))
        self.assertTrue(fps_matches(24.0, None))
        self.assertTrue(fps_matches(0, 24.0))

    def _clip(self, fps):
        src = Path(self.d) / "src" / "A001C001.mov"
        src.parent.mkdir(exist_ok=True)
        src.write_bytes(b"x")
        os.utime(src, (1, 1))
        return SimpleNamespace(path=str(src), filename=src.name, fps=fps,
                               duration_sec=10.0)

    def test_proxy_problem_rejects_wrong_rate(self):
        path = Path(fx.write_proxy_file(self.d, "A001C001", fps=24.0))
        problem = engine._proxy_problem(path, self._clip(23.976))
        self.assertEqual(problem, "is 24 fps but the source is 23.976 fps")
        self.assertIsNone(engine._proxy_problem(path, self._clip(24.0)))
        self.assertIsNone(engine._proxy_problem(path, self._clip(None)))
        # A proxy with no readable rate is still judged on the other checks.
        plain = Path(fx.write_proxy_file(self.d, "A001C002"))
        self.assertIsNone(engine._proxy_problem(plain, self._clip(23.976)))

    def test_detection_marks_wrong_rate_proxy_bad(self):
        root = tempfile.mkdtemp(prefix="ptx_fps_scan_")
        try:
            cam = os.path.join(root, "20261110", "Videos", "C400")
            fx.make_canon_cinema_card(cam, model="C400", letter="F", xfvc=2)
            cards = scan_input_folder(root)
            card = cards[0]
            for c in card.clips:
                c.fps, c.duration_sec = 23.976, 10.0
            pdir = derive_proxy_dir(card)
            stems = [Path(c.filename).stem for c in card.clips]
            fx.write_proxy_file(pdir, stems[0], fps=23.976)
            fx.write_proxy_file(pdir, stems[1], fps=24.0)
            run_preflight_checks(cards, root, root, 0)
            states = {Path(c.filename).stem: (c.proxy_state, c.proxy_problem)
                      for c in card.clips}
            self.assertEqual(states[stems[0]][0], "ok")
            self.assertEqual(states[stems[1]][0], "bad")
            self.assertIn("24 fps", states[stems[1]][1])
        finally:
            shutil.rmtree(root, ignore_errors=True)


_NRT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<NonRealTimeMeta xmlns="urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.30">
  <Duration value="244"/>
  <VideoFormat>
    <VideoFrame videoCodec="F55_X-OCN_ST_8.6K_3:2" captureFps="23.98p" formatFps="23.98p"/>
    <VideoLayout pixel="8640" numOfVerticalLine="5760" aspectRatio="3:2"/>
  </VideoFormat>
  <AudioFormat numOfChannel="4"/>
  <Device manufacturer="Sony" modelName="MPC-3628"/>
</NonRealTimeMeta>
"""

_FX6_NRT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<NonRealTimeMeta xmlns="urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.20">
  <Duration value="1500"/>
  <VideoFormat>
    <VideoFrame videoCodec="AVC_3840_2160_HP@L51" captureFps="25p" formatFps="25p"/>
  </VideoFormat>
  <AudioFormat numOfChannel="4"/>
</NonRealTimeMeta>
"""


def _mediapro(materials):
    rows = "".join(
        f'<Material uri="./Clip/{stem}/{stem}.mxf" type="MXF" dur="{dur}" fps="{fps}" '
        f'ch="{ch}" videoType="F55_X-OCN_ST_8.6K_3:2"/>'
        for stem, dur, fps, ch in materials)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<MediaProfile xmlns="http://xmlns.sony.net/pro/metadata/mediaprofile">'
            f'<Contents>{rows}</Contents></MediaProfile>')


class SidecarMetadataTests(unittest.TestCase):

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="ptx_sidecar_"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _venice(self, stems, with_m01=True, with_mediapro=True):
        card = self.d / "A999CL77"
        paths = []
        for stem in stems:
            folder = card / "Clip" / stem
            folder.mkdir(parents=True)
            (folder / f"{stem}.mxf").write_bytes(b"\x06\x0e\x2b\x34" + b"\x00" * 64)
            if with_m01:
                (folder / f"{stem}M01.xml").write_text(_NRT_XML)
            paths.append(folder / f"{stem}.mxf")
        if with_mediapro:
            (card / "MEDIAPRO.xml").write_text(
                _mediapro([(s, 204, "23.98p", 4) for s in stems]))
        return paths

    def test_parse_sony_fps(self):
        cases = {"23.98p": 23.976, "29.97p": 29.97, "59.94p": 59.94, "24p": 24.0,
                 "25p": 25.0, "50p": 50.0, "60p": 60.0, "47.95p": 47.952,
                 "59.94i": 29.97, "50i": 25.0}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_sony_fps(text), want)
        for bad in ("", None, "fast", "0p"):
            self.assertIsNone(parse_sony_fps(bad))

    def test_codec_labels(self):
        self.assertEqual(sony_codec_label("F55_X-OCN_ST_8.6K_3:2"), "X-OCN ST")
        self.assertEqual(sony_codec_label("F55_X-OCN_LT_8.6K_17:9"), "X-OCN LT")
        self.assertEqual(sony_codec_label("AVC_3840_2160_HP@L51"), "H.264")
        self.assertEqual(sony_codec_label("HEVC_3840_2160_M10@L51"), "H.265")
        self.assertIsNone(sony_codec_label(""))

    def test_sony_m01(self):
        clip = self._venice(["A999C001_220101FH"], with_mediapro=False)[0]
        m = probe_sidecar_metadata(clip)
        self.assertEqual((m.width, m.height, m.fps, m.codec, m.audio_channels),
                         (8640, 5760, 23.976, "X-OCN ST", 4))
        self.assertAlmostEqual(m.duration_sec, 244 / 23.976, places=6)

    def test_sony_m01_raster_from_codec(self):
        folder = self.d / "XDROOT"
        folder.mkdir()
        clip = folder / "C0001.MXF"
        clip.write_bytes(b"x")
        (folder / "C0001M01.XML").write_text(_FX6_NRT_XML)
        m = probe_sidecar_metadata(clip)
        self.assertEqual((m.width, m.height, m.fps, m.codec, m.audio_channels),
                         (3840, 2160, 25.0, "H.264", 4))
        self.assertAlmostEqual(m.duration_sec, 60.0)

    def test_mediapro_only_and_cached_once_per_card(self):
        stems = ["A999C001_220101FH", "A999C002_220101G6"]
        clips = self._venice(stems, with_m01=False)
        ctx = {}
        metas = [probe_sidecar_metadata(c, context=ctx) for c in clips]
        for m in metas:
            self.assertEqual((m.width, m.height, m.fps, m.codec, m.audio_channels),
                             (8640, 5760, 23.976, "X-OCN ST", 4))
            self.assertAlmostEqual(m.duration_sec, 204 / 23.976, places=6)
        cache = ctx["_sidecar_mediapro_cache"]
        card = str(self.d / "A999CL77")
        self.assertIn(card, cache)
        self.assertEqual(len(cache[card]["paths"]), 2)
        # A second lookup reuses the parsed table (file gone, still answers).
        (self.d / "A999CL77" / "MEDIAPRO.xml").unlink()
        self.assertIsNotNone(probe_sidecar_metadata(clips[0], context=ctx))
        self.assertIsNone(probe_sidecar_metadata(clips[0], context={}))

    def test_canon_newsml(self):
        clip = self.d / "A001C001_261110AB_CANON.MXF"
        clip.write_bytes(b"x")
        clip.with_suffix(".XML").write_text(
            '<?xml version="1.0"?><newsMessage xmlns="http://iptc.org/std/nar/2006-10-01/">'
            '<itemSet><newsItem><contentSet>'
            '<remoteContent href="A001C001_261110AB_CANON_Proxy.MP4" rendition="rnd:lowRes" '
            'width="1920" height="1080" videoframerate="23.976" duration="10"/>'
            '<remoteContent href="A001C001_261110AB_CANON.MXF" rendition="rnd:highRes" '
            'width="4096" height="2160" videoframerate="23.976" duration="1200" '
            'durationunit="timeUnit:editUnit" audiochannels="4" videocodec="XF-AVC"/>'
            '</contentSet></newsItem></itemSet></newsMessage>')
        m = probe_sidecar_metadata(clip)
        self.assertEqual((m.width, m.height, m.fps, m.audio_channels, m.codec),
                         (4096, 2160, 23.976, 4, "XF-AVC"))
        self.assertAlmostEqual(m.duration_sec, 1200 / 23.976, places=6)

    def test_canon_video_audio_elements(self):
        clip = self.d / "B001C002.MXF"
        clip.write_bytes(b"x")
        clip.with_suffix(".xml").write_text(
            '<ClipMetadata><video><width>3840</width><height>2160</height>'
            '<frameRate>25</frameRate></video><audio channels="2"/></ClipMetadata>')
        m = probe_sidecar_metadata(clip)
        self.assertEqual((m.width, m.height, m.fps, m.audio_channels), (3840, 2160, 25.0, 2))

    def test_never_raises_on_junk(self):
        clip = self.d / "C0001.MXF"
        clip.write_bytes(b"x")
        self.assertIsNone(probe_sidecar_metadata(clip))
        (self.d / "C0001M01.XML").write_text("<NonRealTimeMeta><Duration value=")
        (self.d / "C0001.XML").write_text('<!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>')
        self.assertIsNone(probe_sidecar_metadata(clip))
        self.assertIsNone(probe_sidecar_metadata(self.d / "nope" / "x.mxf"))
        # The real C400 NewsML (no technical attributes) reads as nothing.
        clip2 = self.d / "D_0001C001.MXF"
        clip2.write_bytes(b"x")
        clip2.with_suffix(".XML").write_text(fx._canon_newsml_xml())
        self.assertIsNone(probe_sidecar_metadata(clip2))

    def test_scan_fills_mxf_metadata(self):
        self._venice(["A999C001_220101FH", "A999C002_220101G6"])
        cards = scan_input_folder(str(self.d))
        clips = [c for card in cards for c in card.clips]
        self.assertEqual(len(clips), 2, [c.filename for c in clips])
        for c in clips:
            self.assertEqual((c.width, c.height, c.fps, c.audio_channels),
                             (8640, 5760, 23.976, 4))
            self.assertAlmostEqual(c.duration_sec, 244 / 23.976, places=6)


if __name__ == "__main__":
    unittest.main()


# ===========================================================================
# Phase C review fixes: LUT staging, VFR-safe fps, pad scaling settings,
# Sony raster, sidecar XML hardening, sidecar LUT matching, bridge pre-render
# Resolve read
# ===========================================================================

import unittest.mock  # noqa: E402
import resolve_backend  # noqa: E402
import media_probe  # noqa: E402
from proxy_verify import _video_fps  # noqa: E402,F401


class _LutRootCase(unittest.TestCase):
    """Hermetic Resolve LUT root (PROXY_TRANSCODER_LUT_DIR) per test."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="ptx_lutsrc_"))
        self.lutroot = Path(tempfile.mkdtemp(prefix="ptx_lutroot_"))
        self._old_env = os.environ.get("PROXY_TRANSCODER_LUT_DIR")
        os.environ["PROXY_TRANSCODER_LUT_DIR"] = str(self.lutroot)
        self.refreshed = 0

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("PROXY_TRANSCODER_LUT_DIR", None)
        else:
            os.environ["PROXY_TRANSCODER_LUT_DIR"] = self._old_env
        for p in (self.d, self.lutroot):
            if p.exists():
                os.chmod(p, 0o755)
            shutil.rmtree(p, ignore_errors=True)

    def project(self):
        def refresh():
            self.refreshed += 1
            return True
        return SimpleNamespace(RefreshLUTList=refresh)

    def clip(self, stem, lut=True):
        p = self.d / f"{stem}.mxf"
        p.write_bytes(b"x")
        if lut:
            (self.d / f"{stem}L01.cube").write_text(f"LUT {stem}")
        return str(p)


class LutStagingTests(_LutRootCase):

    def test_lut_root_env_override_and_mac_default(self):
        self.assertEqual(resolve_backend._resolve_lut_root(), self.lutroot)
        os.environ.pop("PROXY_TRANSCODER_LUT_DIR")
        try:
            if sys.platform == "darwin":
                self.assertEqual(str(resolve_backend._resolve_lut_root()),
                                 "/Library/Application Support/Blackmagic Design/"
                                 "DaVinci Resolve/LUT")
        finally:
            os.environ["PROXY_TRANSCODER_LUT_DIR"] = str(self.lutroot)

    def test_custom_relative_path_inside_lut_root_passes_through(self):
        (self.lutroot / "Sony").mkdir()
        (self.lutroot / "Sony" / "SLog3.cube").write_text("x")
        item = _GraphItem(self.clip("A", lut=False))
        warns = engine._apply_luts(self.project(), _LutTimeline([item]),
                                   profile(lut_mode="custom", lut_path="Sony/SLog3.cube"))
        self.assertEqual(warns, [])
        self.assertEqual(item.graph_luts, [(1, "Sony/SLog3.cube")])
        self.assertFalse((self.lutroot / "_ProxyTranscoder").exists())

    def test_custom_absolute_path_inside_lut_root_becomes_relative(self):
        (self.lutroot / "Show").mkdir()
        lut = self.lutroot / "Show" / "Day.cube"
        lut.write_text("x")
        item = _GraphItem(self.clip("A", lut=False))
        engine._apply_luts(self.project(), _LutTimeline([item]),
                           profile(lut_mode="custom", lut_path=str(lut)))
        self.assertEqual(item.graph_luts, [(1, "Show/Day.cube")])

    def test_custom_relative_missing_is_a_warning(self):
        item = _GraphItem(self.clip("A", lut=False))
        warns = engine._apply_luts(self.project(), _LutTimeline([item]),
                                   profile(lut_mode="custom", lut_path="Nope/x.cube"))
        self.assertIn("wasn't found", warns[0])
        self.assertEqual(item.graph_luts, [])

    def test_external_luts_are_copied_and_deduplicated_refresh_once(self):
        stager = engine.LutStager(run_id="run1")
        items = [_GraphItem(self.clip(s)) for s in ("A001", "A002", "A003")]
        warns = engine._apply_luts(self.project(), _LutTimeline(items),
                                   profile(lut_mode="sidecar"), stager)
        self.assertEqual(warns, [])
        self.assertEqual(self.refreshed, 1)          # once, not per clip
        run_dir = self.lutroot / "_ProxyTranscoder" / "run1"
        self.assertEqual(len(os.listdir(run_dir)), 3)
        for item, stem in zip(items, ("A001", "A002", "A003")):
            ref = item.graph_luts[0][1]
            self.assertTrue(ref.startswith("_ProxyTranscoder/run1/"), ref)
            self.assertEqual((self.lutroot / ref).read_text(), f"LUT {stem}")
        # The same source on a second timeline reuses the staged copy and
        # needs no new refresh.
        again = _GraphItem(items[0].path)
        engine._apply_luts(self.project(), _LutTimeline([again]),
                           profile(lut_mode="sidecar"), stager)
        self.assertEqual(again.graph_luts, items[0].graph_luts)
        self.assertEqual(len(os.listdir(run_dir)), 3)
        self.assertEqual(self.refreshed, 1)
        stager.cleanup()
        self.assertFalse((self.lutroot / "_ProxyTranscoder").exists())

    def test_cleanup_keeps_other_runs(self):
        other = self.lutroot / "_ProxyTranscoder" / "other_run"
        other.mkdir(parents=True)
        stager = engine.LutStager(run_id="mine")
        engine._apply_luts(self.project(), _LutTimeline([_GraphItem(self.clip("A"))]),
                           profile(lut_mode="sidecar"), stager)
        stager.cleanup()
        self.assertFalse(stager.run_dir.exists())
        self.assertTrue(other.exists())

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_unwritable_lut_root_is_a_warning_not_a_crash(self):
        os.chmod(self.lutroot, 0o555)
        item = _GraphItem(self.clip("A"))
        warns = engine._apply_luts(self.project(), _LutTimeline([item]),
                                   profile(lut_mode="sidecar"))
        self.assertEqual(item.graph_luts, [])
        self.assertTrue(any("Couldn't copy the LUT" in w and "writable" in w for w in warns),
                        warns)
        custom = self.d / "Show.cube"
        custom.write_text("x")
        warns = engine._apply_luts(self.project(), _LutTimeline([item]),
                                   profile(lut_mode="custom", lut_path=str(custom)))
        self.assertIn("wasn't applied", warns[0])

    def test_get_lut_readback_is_optional(self):
        class _G:
            def __init__(self):
                self.calls = []

            def SetLUT(self, node, lut):
                self.calls.append(lut)
                return True

            def GetLUT(self, node):
                return ""

        g = _G()
        item = SimpleNamespace(GetNodeGraph=lambda: g, GetName=lambda: "x")
        self.assertTrue(engine._set_item_lut(item, "_ProxyTranscoder/r/x.cube"))


class _StagingCheckProject(_LutRenderProject):
    """Records whether the staged LUTs still exist when Resolve renders."""

    def __init__(self, events, lutroot):
        super().__init__(events)
        self.lutroot = lutroot
        self.staged_at_render = None

    def StartRendering(self, *a, **kw):
        stage = Path(self.lutroot) / "_ProxyTranscoder"
        self.staged_at_render = sorted(p.name for p in stage.rglob("*.cube")) \
            if stage.exists() else []
        return super().StartRendering(*a, **kw)


class LutStagingRenderTests(EngineCase):

    def setUp(self):
        super().setUp()
        self.lutroot = Path(tempfile.mkdtemp(prefix="ptx_lutroot_"))
        self._old_env = os.environ.get("PROXY_TRANSCODER_LUT_DIR")
        os.environ["PROXY_TRANSCODER_LUT_DIR"] = str(self.lutroot)
        first = Path(self.card.clips[0].path)
        first.with_name(first.stem + "L01.cube").write_text("x")

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("PROXY_TRANSCODER_LUT_DIR", None)
        else:
            os.environ["PROXY_TRANSCODER_LUT_DIR"] = self._old_env
        shutil.rmtree(self.lutroot, ignore_errors=True)
        super().tearDown()

    def test_staged_luts_live_through_render_then_are_removed(self):
        proj = _StagingCheckProject(self.events, self.lutroot)
        _, results = self.render(proj, profile(lut_mode="sidecar"), auto_render=True)
        self.assertTrue(results)
        self.assertEqual(len(proj.staged_at_render), 1)      # present while rendering
        self.assertFalse((self.lutroot / "_ProxyTranscoder").exists())   # gone after

    def test_queue_only_render_keeps_staged_luts(self):
        proj = _LutRenderProject(self.events)
        _, results = self.render(proj, profile(lut_mode="sidecar"))
        self.assertTrue(results[0].success)
        staged = list((self.lutroot / "_ProxyTranscoder").rglob("*.cube"))
        self.assertEqual(len(staged), 1)


class ProxyFpsModalTests(unittest.TestCase):

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ptx_fps2_")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_held_last_frame_does_not_skew_rate(self):
        # 23.976 at timescale 24000: delta 1001; last frame held 10x.
        path = fx.write_proxy_file(self.d, "A", stts_entries=[(239, 1001), (1, 10010)])
        self.assertEqual(probe_proxy(path).fps, 23.976)

    def test_single_glitch_frame_and_long_table(self):
        entries = [(1, 1001), (1, 1002)] * 3000 + [(5000, 1001)]
        path = fx.write_proxy_file(self.d, "B", stts_entries=entries)
        self.assertEqual(probe_proxy(path).fps, 23.976)

    def test_no_dominant_delta_falls_back_to_average(self):
        path = fx.write_proxy_file(self.d, "C", stts_entries=[(100, 800), (100, 1200)])
        self.assertAlmostEqual(probe_proxy(path).fps, 24.0, places=2)


class FpsMatchesVfrTests(unittest.TestCase):

    def test_cfr_stays_strict(self):
        self.assertFalse(fps_matches(24.0, 23.976))
        self.assertFalse(fps_matches(29.97, 30.0))
        self.assertFalse(fps_matches(30.0, 29.97))
        self.assertTrue(fps_matches(25.0, 25.0))

    def test_vfr_source_matches_nearest_standard(self):
        self.assertTrue(fps_matches(30.0, 29.831))
        self.assertTrue(fps_matches(29.97, 29.831))
        self.assertTrue(fps_matches(29.97, 28.819))
        self.assertTrue(fps_matches(60.0, 59.72))
        self.assertTrue(fps_matches(59.94, 59.72))
        self.assertFalse(fps_matches(23.976, 29.831))
        self.assertFalse(fps_matches(25.0, 29.831))
        self.assertFalse(fps_matches(30.0, 59.72))
        self.assertFalse(fps_matches(29.5, 29.831))   # proxy not standard

    def test_tolerance_parameter(self):
        self.assertTrue(fps_matches(24.0, 23.976, tolerance=0.05))


class PadScalingPhaseCTests(EngineCase):

    def test_portrait_source_turns_preset_box_portrait(self):
        p = profile(resolution="fit_1080p", scale_mode="pad")
        self.assertEqual(op.output_dimensions(p, 2160, 3840), (1080, 1920))
        self.assertEqual(op.output_dimensions(
            profile(resolution="fit_720p", scale_mode="pad"), 1080, 1920), (720, 1280))
        # An explicit custom box is kept as typed.
        c = profile(resolution="custom", max_width=1920, max_height=1080, scale_mode="pad")
        self.assertEqual(op.output_dimensions(c, 2160, 3840), (1920, 1080))

    def test_small_source_of_other_aspect_is_padded_same_aspect_kept(self):
        p = profile(resolution="fit_1080p", scale_mode="pad")
        self.assertEqual(op.output_dimensions(p, 1920, 804), (1920, 1080))
        self.assertEqual(op.output_dimensions(p, 1280, 720), (1280, 720))

    def test_apply_to_project_render_at_source_and_sizing(self):
        proj = FakeProject()
        op.apply_to_project(proj, resolved(profile(resolution="fit_1080p", scale_mode="pad")),
                            width=8640, height=5760, fps=24.0, target_dir="/x")
        self.assertIs(proj.settings["RenderAtSourceResolution"], False)
        self.assertIs(proj.settings["DisableSizingAndBlankingOutput"], False)
        fit = FakeProject()
        op.apply_to_project(fit, resolved(profile(resolution="fit_1080p")),
                            width=8640, height=5760, fps=24.0, target_dir="/x")
        self.assertIs(fit.settings["RenderAtSourceResolution"], False)
        self.assertNotIn("DisableSizingAndBlankingOutput", fit.settings)
        src = FakeProject()
        op.apply_to_project(src, resolved(profile()), width=3840, height=2160,
                            fps=24.0, target_dir="/x")
        self.assertNotIn("RenderAtSourceResolution", src.settings)

    def test_render_sets_timeline_output_res_never_project_scaling(self):
        proj = _LutRenderProject(self.events)
        for c in self.card.clips:
            c.width, c.height = 8640, 5760
        _, results = self.render(proj, profile(resolution="fit_1080p", scale_mode="pad"))
        self.assertTrue(results[0].success, results[0].error)
        tl = proj.pool.timelines[0].settings
        self.assertEqual(tl["timelineOutputResMatchTimelineRes"], "0")
        self.assertEqual((tl["timelineOutputResolutionWidth"],
                          tl["timelineOutputResolutionHeight"]), ("1920", "1080"))
        self.assertEqual(tl["timelineInputResMismatchBehavior"], "scaleToFit")
        for key in ("timelineInputResMismatchBehavior", "timelineOutputResMismatchBehavior",
                    "timelineOutputResMatchTimelineRes"):
            self.assertNotIn(key, proj.project_settings)


class SonyRasterTests(unittest.TestCase):

    def test_chroma_tokens_are_skipped(self):
        cases = {
            "HD422_1920_1080_2398P": (1920, 1080),
            "MPEG2HD422_1920_1080": (1920, 1080),
            "AVC_422_3840_2160_HP@L51": (3840, 2160),
            "XAVC_422_100_1920_1080": (1920, 1080),
            "AVC_3840_2160_HP@L51": (3840, 2160),
            "AVC_444_4096x2160": (4096, 2160),
            "F55_X-OCN_ST_8.6K_3:2": (8640, 5760),
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(media_probe._sony_raster(text), want)

    def test_implausible_pairs_rejected(self):
        self.assertEqual(media_probe._sony_raster("AVC_422_100"), (None, None))
        self.assertEqual(media_probe._sony_raster("X_100_200"), (None, None))
        self.assertEqual(media_probe._sony_raster("X_7680_640"), (None, None))  # 12:1


class SidecarXmlHardeningTests(unittest.TestCase):

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="ptx_sidecar2_"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_xml_guard(self):
        ok = b'<?xml version="1.0"?><a/>'
        self.assertTrue(media_probe._xml_is_safe(ok))
        for bad in (b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x "y">]><a/>',
                    b'<!doctype a><a/>', b'<a>\x00</a>',
                    b'\xff\xfe<\x00a\x00/\x00>\x00', b'\xfe\xff\x00<\x00a',
                    b'<a><!ENTITY x "y"></a>'):
            with self.subTest(bad=bad[:20]):
                self.assertFalse(media_probe._xml_is_safe(bad))
        p = self.d / "x.xml"
        p.write_bytes(b'<!DOCTYPE a><a/>')
        self.assertIsNone(media_probe._parse_xml(p, 4096))

    def test_parse_sony_fps_interlace(self):
        self.assertEqual(parse_sony_fps("59.94i"), 29.97)
        self.assertEqual(parse_sony_fps("50i"), 25.0)
        self.assertEqual(parse_sony_fps("29.97i"), 29.97)
        self.assertEqual(parse_sony_fps("25i"), 25.0)

    def test_mediapro_uri_resolves_per_folder(self):
        # Two offloads in one tree, both with C0001.MP4; only the MEDIAPRO's
        # own clip may match by path.
        card = self.d / "CardA"
        clip = card / "CLIP" / "C0001.MP4"
        clip.parent.mkdir(parents=True)
        clip.write_bytes(b"x")
        other = card / "OTHER" / "C0001.MP4"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"x")
        (card / "MEDIAPRO.XML").write_text(
            '<MediaProfile xmlns="http://xmlns.sony.net/pro/metadata/mediaprofile">'
            '<Contents><Material uri="./CLIP/C0001.MP4" fps="25p" ch="2" '
            'videoType="AVC_1920_1080_HP@L42" dur="250"/></Contents></MediaProfile>')
        m = probe_sidecar_metadata(clip)
        self.assertEqual((m.width, m.height, m.fps), (1920, 1080, 25.0))
        self.assertIsNone(media_probe._mediapro_entry(other, {}))
        # A bare-name uri still matches by name.
        (card / "MEDIAPRO.XML").write_text(
            '<MediaProfile><Contents><Material uri="C0001.MP4" fps="25p"/>'
            '</Contents></MediaProfile>')
        self.assertIsNotNone(media_probe._mediapro_entry(other, {}))

    def test_newsml_root_and_pruned_renditions(self):
        clip = self.d / "A001C001_CANON.MXF"
        clip.write_bytes(b"x")
        clip.with_suffix(".XML").write_text(
            '<newsItem><contentSet>'
            '<remoteContent rendition="rnd:thumbnail" width="160" height="90">'
            '<video><frameRate>50</frameRate></video></remoteContent>'
            '<remoteContent contenttype="image/jpeg" width="640" height="360"/>'
            '<remoteContent href="A001C001_CANON.MXF" width="4096" height="2160" '
            'videoframerate="25"/></contentSet></newsItem>')
        m = probe_sidecar_metadata(clip)
        self.assertEqual((m.width, m.height, m.fps), (4096, 2160, 25.0))
        clip.with_suffix(".XML").write_text(
            '<SomethingElse><video><width>3840</width><height>2160</height></video>'
            '</SomethingElse>')
        self.assertIsNone(probe_sidecar_metadata(clip))

    def test_nrt_substream_never_overwrites_main_clip(self):
        folder = self.d / "Clip"
        folder.mkdir()
        clip = folder / "C0001.MXF"
        clip.write_bytes(b"x")
        (folder / "C0001M01.XML").write_text(
            '<NonRealTimeMeta><Duration value="250"/>'
            '<VideoFormat><VideoFrame videoCodec="AVC_3840_2160_HP@L51" formatFps="25p"/>'
            '<VideoLayout pixel="3840" numOfVerticalLine="2160"/></VideoFormat>'
            '<AudioFormat numOfChannel="4"/>'
            '<SubStream><VideoFrame videoCodec="AVC_1280_720_MP@L31" formatFps="50p"/>'
            '<VideoLayout pixel="1280" numOfVerticalLine="720"/>'
            '<AudioFormat numOfChannel="2"/></SubStream>'
            '<VideoFrame videoCodec="HEVC_1920_1080" formatFps="30p"/>'
            '</NonRealTimeMeta>')
        m = probe_sidecar_metadata(clip)
        self.assertEqual((m.width, m.height, m.fps, m.codec, m.audio_channels),
                         (3840, 2160, 25.0, "H.264", 4))


class SidecarLutStemTests(unittest.TestCase):

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="ptx_lutstem_"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_longer_clip_numbers_never_match(self):
        clip = self.d / "C001.MXF"
        clip.write_bytes(b"x")
        for name in ("C0010.cube", "C0010L01.cube", "C001X.cube"):
            (self.d / name).write_text("x")
        self.assertIsNone(op.find_sidecar_lut(clip))
        for name, ok in (("C001.cube", True), ("C001L01.cube", True),
                         ("C001_look.cube", True), ("C001-a.cube", True),
                         ("C001.v2.cube", True)):
            with self.subTest(name=name):
                for f in self.d.glob("*.cube"):
                    f.unlink()
                (self.d / name).write_text("x")
                self.assertEqual(op.find_sidecar_lut(clip).name, name)


class BridgePreRenderPropsTests(EngineCase):

    def test_unread_selected_clips_are_read_before_render(self):
        import bridge
        saved = dict(bridge._state)
        try:
            bridge._state.clear()
            for c in self.card.clips:
                c.resolve_props_read = False
            self.card.clips[0].resolve_props_read = True
            seen = []

            def fake_read(resolve, clips):
                seen.extend(c.filename for c in clips)
                for c in clips:
                    c.fps, c.resolve_props_read = 25.0, True
                return clips

            with unittest.mock.patch.object(bridge, "read_clip_properties", fake_read):
                bridge._read_unread_clip_props(object(), self.cards, None)
                self.assertEqual(sorted(seen),
                                 sorted(c.filename for c in self.card.clips[1:]))
                self.assertTrue(all(c.resolve_props_read for c in self.card.clips))
                seen.clear()
                bridge._read_unread_clip_props(object(), self.cards, None)
                self.assertEqual(seen, [])            # nothing left to read
                # Not selected / no Resolve: nothing read.
                self.card.clips[1].resolve_props_read = False
                bridge._read_unread_clip_props(object(), self.cards, ["/elsewhere"])
                bridge._read_unread_clip_props(None, self.cards, None)
                self.assertEqual(seen, [])
        finally:
            bridge._state.clear()
            bridge._state.update(saved)

    def test_handle_render_reads_before_prepare_render(self):
        import bridge
        src = __import__("inspect").getsource(bridge.handle_render)
        self.assertLess(src.index("_read_unread_clip_props("), src.index("prepare_render("))


# ---------------------------------------------------------------------------
# Phase E polish: NTSC fps at coarse timescales, LUT stager hardening,
# optional render keys, sidecar LUT preference, pre-render cancel, NewsML.
# ---------------------------------------------------------------------------

def _rle_stts(timescale, fps, frames):
    """A real encoder's stts for a CFR track at a coarse timescale: each
    frame's time is rounded to the nearest tick, so deltas alternate."""
    times = [round(i * timescale / fps) for i in range(frames + 1)]
    deltas = [b - a for a, b in zip(times, times[1:])]
    entries = []
    for d in deltas:
        if entries and entries[-1][1] == d:
            entries[-1] = (entries[-1][0] + 1, d)
        else:
            entries.append((1, d))
    return entries


class NtscCoarseTimescaleFpsTests(unittest.TestCase):

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ptx_fps3_")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _fps(self, name, timescale, fps, frames=2400, extra=()):
        entries = _rle_stts(timescale, fps, frames) + list(extra)
        path = fx.write_proxy_file(self.d, name, stts_entries=entries,
                                   stts_timescale=timescale)
        return probe_proxy(path).fps

    def test_timescale_600_ntsc(self):
        self.assertEqual(self._fps("a", 600, 24000 / 1001), 23.976)
        self.assertEqual(self._fps("b", 600, 30000 / 1001), 29.97)

    def test_timescale_1000_integer_30(self):
        self.assertEqual(self._fps("c", 1000, 30.0), 30.0)

    def test_held_frame_still_ignored_at_coarse_timescale(self):
        self.assertEqual(self._fps("d", 600, 24000 / 1001, extra=[(1, 5000)]), 23.976)

    def test_single_standard_rate_table(self):
        import proxy_verify
        src = Path(proxy_verify.__file__).read_text()
        self.assertEqual(src.count("\n_STANDARD_RATES = "), 1)
        self.assertIn(239.76, proxy_verify._STANDARD_RATES)


class LutStagerHardeningTests(unittest.TestCase):

    def setUp(self):
        self.lutroot = Path(tempfile.mkdtemp(prefix="ptx_lutroot2_"))
        self.src = Path(tempfile.mkdtemp(prefix="ptx_lutsrc_"))

    def tearDown(self):
        for d in (self.lutroot, self.src):
            for p in [d, *d.rglob("*")]:
                if hasattr(os, "chflags"):
                    try:
                        os.chflags(p, 0)
                    except OSError:
                        pass
            shutil.rmtree(d, ignore_errors=True)

    def test_locked_source_copy_is_still_removable(self):
        lut = self.src / "A001C001.cube"
        lut.write_text("LUT_3D_SIZE 2\n")
        if hasattr(os, "chflags") and hasattr(__import__("stat"), "UF_IMMUTABLE"):
            import stat
            try:
                os.chflags(lut, stat.UF_IMMUTABLE)
            except OSError:
                pass
        st = engine.LutStager(run_id="run1", root=self.lutroot)
        ref, problem = st.resolve(str(lut))
        self.assertIsNone(problem)
        self.assertTrue((self.lutroot / ref).is_file())
        st.cleanup()
        self.assertFalse((self.lutroot / "_ProxyTranscoder").exists())

    def test_uses_copyfile_not_copy2(self):
        lut = self.src / "x.cube"
        lut.write_text("x")
        import resolve_backend
        with unittest.mock.patch.object(resolve_backend.shutil, "copy2",
                                        side_effect=AssertionError("copy2")):
            ref, problem = engine.LutStager(run_id="r", root=self.lutroot).resolve(str(lut))
        self.assertIsNone(problem)
        self.assertIsNotNone(ref)

    def test_relative_path_never_resolves_against_cwd(self):
        (self.src / "rel.cube").write_text("x")
        old = os.getcwd()
        os.chdir(self.src)
        try:
            ref, problem = engine.LutStager(run_id="r", root=self.lutroot).resolve("rel.cube")
        finally:
            os.chdir(old)
        self.assertIsNone(ref)
        self.assertIn("Resolve's LUT folder", problem)
        self.assertFalse((self.lutroot / "_ProxyTranscoder").exists())
        # Inside the LUT root, a relative path is passed straight through.
        (self.lutroot / "Show").mkdir()
        (self.lutroot / "Show" / "look.cube").write_text("x")
        ref, problem = engine.LutStager(run_id="r", root=self.lutroot).resolve("Show/look.cube")
        self.assertEqual((ref, problem), ("Show/look.cube", None))

    def test_stale_run_folders_are_swept(self):
        base = self.lutroot / "_ProxyTranscoder"
        old_run, new_run = base / "old_run", base / "recent_run"
        for d in (old_run, new_run):
            d.mkdir(parents=True)
            (d / "a.cube").write_text("x")
        eight_days = __import__("time").time() - 8 * 24 * 3600
        os.utime(old_run, (eight_days, eight_days))
        lut = self.src / "x.cube"
        lut.write_text("x")
        st = engine.LutStager(run_id="now", root=self.lutroot)
        st.resolve(str(lut))
        self.assertFalse(old_run.exists())
        self.assertTrue(new_run.exists())
        self.assertTrue(st.run_dir.exists())

    def test_failed_refresh_stays_dirty(self):
        def boom():
            raise RuntimeError("no")
        lut = self.src / "x.cube"
        lut.write_text("x")
        st = engine.LutStager(run_id="r", root=self.lutroot)
        st.resolve(str(lut))
        st.refresh(SimpleNamespace(RefreshLUTList=boom))
        self.assertTrue(st.dirty)
        self.assertFalse(st.refreshed)
        calls = []
        st.refresh(SimpleNamespace(RefreshLUTList=lambda: calls.append(1)))
        self.assertEqual(calls, [1])
        self.assertTrue(st.refreshed)
        self.assertFalse(st.dirty)


class OptionalRenderKeyTests(unittest.TestCase):

    def test_size_keys_are_their_own_calls(self):
        p = profile(resolution="fit_1080p", scale_mode="pad")
        proj = FakeProject(refuse_keys={"RenderAtSourceResolution",
                                        "DisableSizingAndBlankingOutput"})
        err, warnings = op.apply_to_project(proj, resolved(p), width=3840, height=2160,
                                           fps=23.976, target_dir="/out")
        self.assertIsNone(err)
        main = next(c for c in proj.settings_calls if "TargetDir" in c)
        self.assertNotIn("RenderAtSourceResolution", main)
        self.assertNotIn("DisableSizingAndBlankingOutput", main)
        self.assertIn({"RenderAtSourceResolution": False}, proj.settings_calls)
        self.assertIn({"DisableSizingAndBlankingOutput": False}, proj.settings_calls)
        self.assertEqual(len([w for w in warnings if "refused" in w]), 2, warnings)
        self.assertFalse(any("problem applying the render settings" in w for w in warnings))
        self.assertTrue(next(iter(proj.settings_calls[-1])) == "VideoQuality"
                        or "VideoQuality" not in proj.settings)


class SidecarLutPreferenceTests(unittest.TestCase):

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="ptx_lut2_"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _touch(self, *names):
        for n in names:
            (self.d / n).write_text("x")

    def test_exact_then_index_then_separator(self):
        self._touch("A001C001.mov", "A001C001_alt.cube", "A001C001L01.cube")
        self.assertEqual(op.find_sidecar_lut(self.d / "A001C001.mov").name, "A001C001L01.cube")
        self._touch("A001C001.cube")
        self.assertEqual(op.find_sidecar_lut(self.d / "A001C001.mov").name, "A001C001.cube")

    def test_other_clips_separator_lut_is_not_taken(self):
        self._touch("A001C001.mov", "A001C001_220101FH.mxf", "A001C001_220101FHL01.cube")
        self.assertIsNone(op.find_sidecar_lut(self.d / "A001C001.mov"))
        self.assertEqual(op.find_sidecar_lut(self.d / "A001C001_220101FH.mxf").name,
                         "A001C001_220101FHL01.cube")

    def test_separator_lut_without_competing_clip_still_matches(self):
        self._touch("A001C001.mov", "A001C001_look.cube")
        self.assertEqual(op.find_sidecar_lut(self.d / "A001C001.mov").name, "A001C001_look.cube")


class _NeverStartProject(RecordingProject):
    def __init__(self, events, **kw):
        super().__init__(events, **kw)
        self.started = False
        self.rendering = False

    def StartRendering(self, *a, **kw):
        self.started = True
        return super().StartRendering(*a, **kw)

    def IsRenderingInProgress(self):
        return self.rendering


class PreRenderCancelTests(EngineCase):

    def test_cancel_check_before_start_rendering(self):
        proj = _NeverStartProject(self.events)
        _, results = self.render(proj, auto_render=True, cancel_check=lambda: True)
        self.assertFalse(proj.started)
        self.assertTrue(results)
        self.assertTrue(all(not r.success for r in results))
        self.assertTrue(all("Cancelled" in (r.error or "") for r in results))

    def test_no_cancel_still_renders(self):
        proj = _NeverStartProject(self.events)
        self.render(proj, auto_render=True, cancel_check=lambda: False)
        self.assertTrue(proj.started)


class LutCleanupLifecycleTests(EngineCase):

    def setUp(self):
        super().setUp()
        self.lutroot = Path(tempfile.mkdtemp(prefix="ptx_lutroot3_"))
        self._old_env = os.environ.get("PROXY_TRANSCODER_LUT_DIR")
        os.environ["PROXY_TRANSCODER_LUT_DIR"] = str(self.lutroot)
        first = Path(self.card.clips[0].path)
        first.with_name(first.stem + "L01.cube").write_text("x")

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("PROXY_TRANSCODER_LUT_DIR", None)
        else:
            os.environ["PROXY_TRANSCODER_LUT_DIR"] = self._old_env
        shutil.rmtree(self.lutroot, ignore_errors=True)
        super().tearDown()

    def _staged(self):
        return list((self.lutroot / "_ProxyTranscoder").rglob("*.cube"))

    def test_queue_only_with_nothing_queued_cleans_up(self):
        proj = _LutRenderProject(self.events)
        proj.accept_codec = False                    # Resolve won't take the codec,
        proj.current = {"format": "mxf_op1a", "codec": "DNxHR"}   # so nothing queues
        _, results = self.render(proj, profile(lut_mode="sidecar"))
        self.assertFalse(any(r.success for r in results))
        self.assertEqual(self._staged(), [])

    def test_still_rendering_keeps_staged_luts(self):
        class Busy(_LutRenderProject):
            def StartRendering(self, *a, **kw):
                raise RuntimeError("Resolve went away mid-render")

            def IsRenderingInProgress(self):
                return True
        proj = Busy(self.events)
        with self.assertRaises(RuntimeError):
            self.render(proj, profile(lut_mode="sidecar"), auto_render=True)
        self.assertEqual(len(self._staged()), 1)


class BridgeCancelBeforeRenderTests(unittest.TestCase):

    def test_cancel_checked_before_prepare_and_start(self):
        import inspect
        import bridge
        src = inspect.getsource(bridge.handle_render)
        read = src.index("_read_unread_clip_props(")
        prep = src.index("plan = proxy_mod.prepare_render(")
        first_check = src.index("_cancel_render.is_set()", read)
        self.assertLess(first_check, prep)
        self.assertIn("_cancel_render.is_set()", src[prep:src.index("specs = plan.specs")])
        call = src[src.index("results = render_proxies("):]
        self.assertIn("cancel_check=_cancel_render.is_set", call[:call.index("\n        )\n")])
        self.assertIn("_refine_card_from_clips(card)", src)

    def test_cancel_during_clip_read_returns_cancelled_without_prepare(self):
        import bridge
        from unittest import mock
        root = tempfile.mkdtemp(prefix="ptx_cancel_")
        saved = dict(bridge._state)
        try:
            fx.make_canon_cinema_card(os.path.join(root, "C400"), model="C400",
                                      letter="F", xfvc=1)
            bridge._state.clear()
            bridge._state.update(cards_raw=scan_input_folder(root), output_path=root,
                                 scan_path=root)

            def read_then_cancel(*a, **kw):
                bridge._cancel_render.set()
                return []
            with mock.patch.object(bridge, "setup_resolve_env", lambda: None), \
                    mock.patch.object(bridge, "connect_to_resolve", lambda: object()), \
                    mock.patch.object(bridge, "_read_unread_clip_props", read_then_cancel), \
                    mock.patch.object(bridge.proxy_mod, "prepare_render",
                                      side_effect=AssertionError("prepare_render")):
                bridge._streaming_active.set()
                out = bridge.handle_render({"output_path": root}, 1)
            self.assertTrue(out["cancelled"])
            self.assertEqual(out["results"], [])
        finally:
            bridge._cancel_render.clear()
            bridge._state.clear()
            bridge._state.update(saved)
            shutil.rmtree(root, ignore_errors=True)


class NewsmlHrefProxyPruneTests(unittest.TestCase):

    def test_proxy_href_subtree_is_pruned(self):
        d = Path(tempfile.mkdtemp(prefix="ptx_newsml_"))
        try:
            clip = d / "A001C001_261110AB_CANON.MXF"
            clip.write_bytes(b"x")
            clip.with_suffix(".XML").write_text(
                '<?xml version="1.0"?><newsMessage><itemSet><newsItem><contentSet>'
                '<remoteContent href="A001C001_261110AB_CANON_Proxy.MP4">'
                '<video width="1280" height="720" videoframerate="23.98"/>'
                '<audio channels="2"/></remoteContent>'
                '<remoteContent href="A001C001_261110AB_CANON.MXF" duration="10" '
                'durationunit="seconds">'
                '<video width="3840" height="2160" videoframerate="23.98"/>'
                '<audio channels="4"/></remoteContent>'
                '</contentSet></newsItem></itemSet></newsMessage>')
            m = probe_sidecar_metadata(clip)
            self.assertEqual((m.width, m.height, m.audio_channels), (3840, 2160, 4))
        finally:
            shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# Speed work: caches and fast paths must not change any result
# ---------------------------------------------------------------------------

class ProbeProxyCacheTests(unittest.TestCase):
    """probe_proxy caches by (path, mtime_ns, size); any rewrite re-probes."""

    def setUp(self):
        import proxy_verify
        self.pv = proxy_verify
        proxy_verify.clear_probe_cache()
        self.d = Path(tempfile.mkdtemp(prefix="ptx_probe_cache_"))

    def tearDown(self):
        self.pv.clear_probe_cache()
        shutil.rmtree(self.d, ignore_errors=True)

    def test_unchanged_file_is_answered_from_cache(self):
        from unittest import mock
        p = fx.write_proxy_file(str(self.d), "A001C001", duration_sec=10.0)
        first = self.pv.probe_proxy(p)
        self.assertTrue(first.complete)
        with mock.patch.object(self.pv, "_probe_quicktime",
                               side_effect=AssertionError("re-probed")):
            again = self.pv.probe_proxy(p)
        self.assertIs(again, first)

    def test_rewrite_with_new_size_reprobes(self):
        p = fx.write_proxy_file(str(self.d), "A001C001", duration_sec=10.0)
        self.assertTrue(self.pv.probe_proxy(p).complete)
        fx.write_proxy_file(str(self.d), "A001C001", broken="no_moov")
        self.assertFalse(self.pv.probe_proxy(p).complete)

    def test_same_size_new_mtime_reprobes(self):
        p = fx.write_proxy_file(str(self.d), "A001C001", duration_sec=10.0)
        self.assertAlmostEqual(self.pv.probe_proxy(p).duration_sec, 10.0, places=2)
        st = os.stat(p)
        # Same byte count, different content (shorter duration) and mtime.
        fx.write_proxy_file(str(self.d), "A001C001", duration_sec=4.0)
        self.assertEqual(os.stat(p).st_size, st.st_size)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
        self.assertAlmostEqual(self.pv.probe_proxy(p).duration_sec, 4.0, places=2)

    def test_missing_file_message_unchanged_and_not_cached(self):
        p = str(self.d / "gone.mov")
        probe = self.pv.probe_proxy(p)
        self.assertFalse(probe.complete)
        self.assertIn("couldn't be read", probe.problem)
        self.assertEqual(len(self.pv._PROXY_PROBE_CACHE), 0)
        self.assertIn("isn't a proxy type",
                      self.pv.probe_proxy(str(self.d / "x.txt")).problem)

    def test_cache_is_bounded(self):
        from unittest import mock
        p = fx.write_proxy_file(str(self.d), "A001C001")
        with mock.patch.object(self.pv, "_PROXY_PROBE_CACHE_MAX", 2):
            for i in range(4):
                os.utime(p, ns=(0, 10_000_000_000 + i))
                self.pv.probe_proxy(p)
            self.assertEqual(len(self.pv._PROXY_PROBE_CACHE), 2)


class HeaderFastPathTests(unittest.TestCase):
    """The bytes pre-check skips decoding only when no decoding could match."""

    def setUp(self):
        import detectors
        self.det = detectors
        self.root = tempfile.mkdtemp(prefix="ptx_fastpath_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _decoded_has(self, data, tokens):
        texts = (data.decode("ascii", "ignore"), data.decode("utf-16-be", "ignore"),
                 data.decode("utf-16-le", "ignore"))
        return any(t in x for t in tokens for x in texts)

    def test_trigger_tokens_cover_every_model_key(self):
        for key in self.det.ARRIDetector.MODEL_MAP:
            self.assertTrue(any(t in key for t in self.det.ARRIDetector._MODEL_TRIGGER_TOKENS), key)
        for key in self.det.CanonDetector.MODEL_MAP:
            self.assertIn("EOS", key)

    def test_precheck_is_sound_against_the_decoders(self):
        import random
        rng = random.Random(7)
        alpha = [b"\x00", b"A", b"L", b"E", b"X", b"R", b"I", b"M", b"\xd8", b"\xdc",
                 b"\xff", b"\x00A", b"A\x00", b"\x00R", b"R\x00", b"\x00I", b"I\x00"]
        tokens = ("ALEXA", "AMIRA", "ARRI")
        hits = 0
        for _ in range(40000):
            s = b"".join(rng.choice(alpha) for _ in range(rng.randint(0, 20)))
            if self._decoded_has(s, tokens):
                hits += 1
                self.assertTrue(self.det._head_may_contain(s, tokens), s)
        self.assertGreater(hits, 10)
        # A lone surrogate between letters joins them in utf-16 'ignore'.
        joined = "AL".encode("utf-16-be") + b"\xd8\x00" + "EXA".encode("utf-16-be")
        self.assertTrue(self._decoded_has(joined, ("ALEXA",)))
        self.assertTrue(self.det._head_may_contain(joined, ("ALEXA",)))
        self.assertFalse(self.det._head_may_contain(os.urandom(0) + b"\x00" * 4096, tokens))

    def _arri_file(self, encode, name="A001C001_240612_R1XY.mxf", extra=b""):
        sub = os.path.join(self.root, encode.__name__ if hasattr(encode, "__name__") else "x")
        os.makedirs(sub, exist_ok=True)
        path = os.path.join(sub, name)
        with open(path, "wb") as f:
            f.write(b"\x06\x0e\x2b\x34" + b"\x00" * 4096 + extra
                    + encode("ARRI MXF") + b"\x00\x00" + encode("ALEXA Mini LF")
                    + b"\x00" * 4096)
        return path

    def test_arri_header_found_in_every_encoding(self):
        for enc in ("ascii", "utf-16-be", "utf-16-le"):
            def encode(s, _e=enc):
                return s.encode(_e)
            encode.__name__ = enc.replace("-", "")
            r = self.det.classify_media_file(self._arri_file(encode), {})
            self.assertEqual((r.camera_type, r.camera_label, r.confidence),
                             ("ARRI", "Alexa Mini LF", "strong"), enc)

    def test_canon_header_found_in_every_encoding(self):
        for enc in ("ascii", "utf-16-be", "utf-16-le"):
            card = os.path.join(self.root, "canon_" + enc)
            os.makedirs(card)
            path = os.path.join(card, "A003C012_240612.mxf")
            with open(path, "wb") as f:
                f.write(b"\x06\x0e\x2b\x34" + b"\x00" * 4096
                        + "Canon EOS C400".encode(enc) + b"\x00\x00" + b"\x00" * 4096)
            r = self.det.classify_media_file(path, {})
            self.assertEqual((r.camera_type, r.camera_label), ("Canon_MXF", "C400"), enc)

    def test_blackmagic_utf16_model_found(self):
        for enc in ("utf-16-be", "utf-16-le"):
            card = os.path.join(self.root, "bmd_" + enc)
            os.makedirs(card)
            path = os.path.join(card, "clip.mov")
            with open(path, "wb") as f:
                # Even-length prefix so the UTF-16 text is aligned.
                f.write(b"\x00\x00\x00\x18ftypqt  blackmagic-design\x00"
                        + "URSA Cine 12K LF".encode(enc) + b"\x00" * 8192)
            r = self.det.classify_media_file(path, {})
            self.assertEqual((r.camera_type, r.camera_label),
                             ("Blackmagic", self.det.BlackmagicDetector.MODEL_MAP["URSA Cine 12K LF"]), enc)

    def test_header_without_tokens_stays_unclaimed_by_header(self):
        card = fx.make_fake_alexa_token_card(self.root, folder_name="fake")
        mxf = next(Path(card).rglob("*.mxf"))
        r = self.det.classify_media_file(str(mxf), {})
        self.assertEqual((r.camera_type, r.confidence), ("ARRI", "inferred"))
        plain = os.path.join(self.root, "plain")
        os.makedirs(plain)
        p = os.path.join(plain, "A001C001_240612_R1XY.mxf")
        with open(p, "wb") as f:
            f.write(b"\x06\x0e\x2b\x34" + b"\x00" * 9000)
        self.assertEqual(self.det._arri_detector._detect_model_from_file_header(p, {}),
                         (None, False))

    def test_genuine_conflict_still_flagged(self):
        """BMD marker + trustworthy ARRI header in one cinema-named .mov."""
        card = os.path.join(self.root, "conflict")
        os.makedirs(card)
        path = os.path.join(card, "A001C001_240612_R1XY.mov")
        with open(path, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypqt  blackmagic-design\x00"
                    + "com.arri".encode("utf-16-le") + b"\x00\x00"
                    + "ALEXA 35".encode("utf-16-le") + b"\x00" * 8192)
        r = self.det.classify_media_file(path, {})
        self.assertEqual(r.confidence, "conflicting")
        self.assertEqual({c[0] for c in r.candidates}, {"ARRI", "Blackmagic"})

    def test_file_head_is_read_once_and_extended(self):
        from unittest import mock
        import builtins
        path = os.path.join(self.root, "head.bin")
        blob = os.urandom(600 * 1024)
        with open(path, "wb") as f:
            f.write(blob)
        ctx = {}
        real_open = builtins.open
        opens = []

        def counting_open(p, *a, **kw):
            if p == path:
                opens.append(p)
            return real_open(p, *a, **kw)
        with mock.patch("builtins.open", counting_open):
            self.assertEqual(self.det._read_file_head(path, 131072, ctx), blob[:131072])
            self.assertEqual(self.det._read_file_head(path, 524288, ctx), blob[:524288])
            self.assertEqual(self.det._read_file_head(path, 131072, ctx), blob[:131072])
            self.assertEqual(self.det._read_file_head(path, 524288, ctx), blob[:524288])
        self.assertEqual(len(opens), 2)  # head, then only the remainder



class BridgeResolveCacheTests(unittest.TestCase):

    class FakeProj:
        def __init__(self, name="P1"):
            self.name = name
            self.calls = {"formats": 0, "codecs": 0}

        def GetName(self):
            return self.name

        def GetRenderFormats(self):
            self.calls["formats"] += 1
            return dict(FORMATS)

        def GetRenderCodecs(self, fmt):
            self.calls["codecs"] += 1
            return dict(CODECS.get(fmt, {}))

    class FakeResolve:
        def __init__(self, project, version="21.2", alive=True):
            self.project = project
            self.version = version
            self.alive = alive

        def GetVersionString(self):
            if not self.alive:
                raise RuntimeError("Resolve went away")
            return self.version

        def GetProjectManager(self):
            outer = self

            class PM:
                def GetCurrentProject(self):
                    return outer.project
            return PM()

    def setUp(self):
        import bridge
        self.bridge = bridge
        self.saved = dict(bridge._state)
        bridge._state.clear()
        bridge._state.update(cards_raw=[], output_path="", resolve=None)

    def tearDown(self):
        self.bridge._state.clear()
        self.bridge._state.update(self.saved)

    def test_check_resolve_reuses_live_connection(self):
        from unittest import mock
        self.bridge._state["resolve"] = self.FakeResolve(self.FakeProj())
        with mock.patch.object(self.bridge, "setup_resolve_env",
                               side_effect=AssertionError("env")), \
                mock.patch.object(self.bridge, "connect_to_resolve",
                                  side_effect=AssertionError("reconnect")):
            out = self.bridge.handle_check_resolve({})
        self.assertEqual(out, {"connected": True, "version": "21.2"})

    def test_check_resolve_reconnects_when_connection_dies(self):
        from unittest import mock
        dead = self.FakeResolve(self.FakeProj(), alive=False)
        fresh = self.FakeResolve(self.FakeProj(), version="21.3")
        self.bridge._state["resolve"] = dead
        with mock.patch.object(self.bridge, "setup_resolve_env", lambda: None), \
                mock.patch.object(self.bridge, "connect_to_resolve", lambda: fresh):
            out = self.bridge.handle_check_resolve({})
        self.assertEqual(out, {"connected": True, "version": "21.3"})
        self.assertIs(self.bridge._state["resolve"], fresh)

    def test_disconnect_clears_render_options_cache(self):
        from unittest import mock
        proj = self.FakeProj()
        res = self.FakeResolve(proj)
        self.bridge._state["resolve"] = res
        p = op.default_profile()
        self.assertEqual(op.check_profile(self.bridge._render_options_project(res), p)["status"], "ok")
        self.assertIn("render_options_cache", self.bridge._state)
        res.alive = False
        with mock.patch.object(self.bridge, "setup_resolve_env", lambda: None), \
                mock.patch.object(self.bridge, "connect_to_resolve", lambda: None):
            out = self.bridge.handle_check_resolve({})
        self.assertEqual(out, {"connected": False, "version": None})
        self.assertNotIn("render_options_cache", self.bridge._state)
        self.assertIsNone(self.bridge._state["resolve"])

    def test_render_options_cached_per_project(self):
        from unittest import mock
        proj = self.FakeProj("P1")
        res = self.FakeResolve(proj)
        self.bridge._state["resolve"] = res
        with mock.patch.object(self.bridge, "connect_to_resolve",
                               side_effect=AssertionError("reconnect")):
            first = self.bridge.handle_render_options({})
            n_formats, n_codecs = proj.calls["formats"], proj.calls["codecs"]
            second = self.bridge.handle_render_options({})
            p = op.default_profile()
            check = op.check_profile(self.bridge._render_options_project(res), p)
        self.assertEqual(first, second)
        self.assertEqual(check["status"], "ok")
        self.assertEqual(proj.calls, {"formats": n_formats, "codecs": n_codecs})
        # Another project open in the same Resolve: fetched again.
        other = self.FakeProj("P2")
        res.project = other
        self.bridge.handle_render_options({})
        self.assertEqual(other.calls["formats"], 1)

    def test_errors_and_empty_answers_are_not_cached(self):
        proj = self.FakeProj()
        res = self.FakeResolve(proj)
        self.bridge._state["resolve"] = res
        p = op.default_profile()
        proj.GetRenderFormats = lambda: {}
        self.assertEqual(op.check_profile(self.bridge._render_options_project(res), p)["status"],
                         "unverified")

        def boom():
            raise RuntimeError("busy")
        proj.GetRenderFormats = boom
        self.assertEqual(op.check_profile(self.bridge._render_options_project(res), p)["status"],
                         "unverified")
        del proj.GetRenderFormats
        self.assertEqual(op.check_profile(self.bridge._render_options_project(res), p)["status"],
                         "ok")


class SharedReorgWalkTests(unittest.TestCase):
    """build_reorganize_plan's single walk gives each finder exactly what its
    own os.walk gave."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_walk_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _tree(self):
        r = self.root
        fx.make_audio_card(r)
        fx.make_photo_card(r)
        fx.make_unknown_video_card(os.path.join(r, "misc"))
        fx.make_photo_card_with_hidden_video(os.path.join(r, "p2"))
        fx.make_sony_m4root_card(os.path.join(r, "sony"))
        fx.make_cinemadng_sequence(r)
        for d in ("PRIVATE/DCIM/100X", "Reports/DCIM/100Y", ".hidden/DCIM/100Z",
                  "A001_Proxy/sub", "x_Reports"):
            os.makedirs(os.path.join(r, d), exist_ok=True)
        for f in ("PRIVATE/DCIM/100X/IMG_1.JPG", "Reports/DCIM/100Y/IMG_2.JPG",
                  ".hidden/DCIM/100Z/IMG_3.JPG", "A001_Proxy/sub/t.wav", "x_Reports/a.mov"):
            with open(os.path.join(r, f), "wb") as fh:
                fh.write(b"\x00" * 64)

    def test_finders_match_live_walks(self):
        self._tree()
        cards = scan_input_folder(self.root)
        vpaths = [str(Path(c.card_folder)) for c in cards]
        for top in (self.root, self.root + os.sep):
            entries = engine._walk_pruned_common(top)
            self.assertEqual(engine._find_unclassified_media_folders(top, vpaths),
                             engine._find_unclassified_media_folders(top, vpaths, walk_entries=entries))
            for finder in (engine._find_audio_folders, engine._find_photo_folders):
                b1, b2 = [], []
                live = finder(top, exclude_paths=vpaths, blocked_out=b1)
                shared = finder(top, exclude_paths=vpaths, blocked_out=b2, walk_entries=entries)
                self.assertEqual(live, shared, finder.__name__)
                self.assertEqual(b1, b2, finder.__name__)
            self.assertTrue(engine._find_photo_folders(top, exclude_paths=vpaths))

    def test_yyyymmdd_parse_matches_strptime(self):
        from datetime import datetime
        for s in ("20260203", "20261303", "20260230", "20240229", "00000101",
                  "2026023", "2026 2 3", "2026-02-03", "２０２６０２０３", "20261512"):
            try:
                want = datetime.strptime(s, "%Y%m%d")
            except ValueError:
                want = ValueError
            try:
                got = engine._parse_yyyymmdd(s)
            except ValueError:
                got = ValueError
            self.assertEqual(got, want, s)
        with self.assertRaises(TypeError):
            engine._parse_yyyymmdd(None)


class RenderPollTests(unittest.TestCase):

    def test_poll_is_half_second_and_windows_use_monotonic_clock(self):
        import inspect
        import resolve_backend
        src = inspect.getsource(resolve_backend)
        loop = src[src.index("max_wait = 28800"):src.index('log.info("Rendering complete!")')]
        self.assertIn("poll_interval = 0.5", loop)
        self.assertIn("time.sleep(poll_interval)", loop)
        self.assertIn("stall_time = now_mono - stall_started", loop)
        self.assertIn("elapsed = now_mono - wait_started", loop)
        self.assertNotIn("+= 2", loop)


# ---------------------------------------------------------------------------
# Pass 1 audit fixes: bridge streaming/busy/cancel, render backend, profiles.
# ---------------------------------------------------------------------------

class _BridgeCase(unittest.TestCase):
    """Captures bridge JSON output and restores bridge globals afterwards."""

    def setUp(self):
        import bridge
        self.bridge = bridge
        self.out = []
        self._saved_state = dict(bridge._state)
        self._saved_streaming = dict(bridge.STREAMING_METHODS)
        self._patch = mock.patch.object(bridge, "_write_json",
                                        lambda obj: self.out.append(obj) or True)
        self._patch.start()
        bridge._streaming_active.clear()
        bridge._cancel_render.clear()
        bridge._cancel_reorg.clear()

    def tearDown(self):
        b = self.bridge
        self._patch.stop()
        b.STREAMING_METHODS.clear()
        b.STREAMING_METHODS.update(self._saved_streaming)
        b._streaming_active.clear()
        b._cancel_render.clear()
        b._cancel_reorg.clear()
        b._state.clear()
        b._state.update(self._saved_state)

    def route(self, method, params=None, rid=1):
        return self.bridge._route_request({"id": rid, "method": method,
                                           "params": params or {}})


from unittest import mock  # noqa: E402  (used by the Pass 1 tests below)
import threading  # noqa: E402


class BridgeStreamingFlagTests(_BridgeCase):
    """H1: _streaming_active is cleared whatever the streaming handler does."""

    def test_early_return_and_exception_clear_flag(self):
        b = self.bridge
        for handler in (lambda p, rid: {"replan_required": True},
                        lambda p, rid: (_ for _ in ()).throw(RuntimeError("boom"))):
            b.STREAMING_METHODS["render"] = handler
            t = self.route("render")
            self.assertIsNotNone(t)
            t.join(5)
            self.assertFalse(b._streaming_active.is_set(), "bridge stuck busy")
        self.assertIn("result", self.out[0])
        self.assertIn("error", self.out[1])

    def test_replan_required_clears_flag(self):
        b = self.bridge
        rebuilt = SimpleNamespace(needs_review=[{"source": "/x"}], blocked=[],
                                  moves=[], to_dict=lambda: {"moves": []})
        b._state.update(cards_raw=[], reorg_assignments=None,
                        reorg_folder_template="standard",
                        reorg_plan=SimpleNamespace(moves=[], job_name="old",
                                                   scan_path="/s", root_path="/s/old"))
        with mock.patch.object(b, "build_reorganize_plan", return_value=rebuilt):
            t = self.route("reorganize_execute", {"job_name": "new"})
            t.join(5)
        self.assertFalse(b._streaming_active.is_set())
        self.assertTrue(self.out[-1]["result"]["replan_required"])


class BridgeBusyTests(_BridgeCase):
    """H2: no join on the stdin loop; busy error / immediate answers."""

    def test_mutating_methods_get_busy_error_while_streaming(self):
        b = self.bridge
        b._streaming_active.set()
        for i, method in enumerate(("scan", "preflight", "refresh_destination",
                                    "render", "reorganize_plan", "reorganize_execute",
                                    "reorganize_undo", "render_options",
                                    "check_output_profile", "save_output_profiles")):
            self.assertIsNone(self.route(method, rid=i))
            err = self.out[-1]["error"]
            self.assertEqual(err["code"], -32000, method)
            self.assertEqual(err["message"], "Another operation is in progress")

    def test_read_only_and_interrupts_answer_while_streaming(self):
        b = self.bridge
        b._streaming_active.set()
        self.route("ping")
        self.assertEqual(self.out[-1]["result"], "pong")
        self.route("get_log_path")
        self.assertIn("path", self.out[-1]["result"])
        self.route("cancel_reorganize")
        self.assertTrue(b._cancel_reorg.is_set())
        self.route("cancel")
        self.assertTrue(b._cancel_render.is_set())

    def test_main_loop_never_joins(self):
        import inspect
        src = inspect.getsource(self.bridge.main) + inspect.getsource(self.bridge._route_request)
        self.assertNotIn("render_thread.join()", src)

    def test_broken_pipe_is_swallowed(self):
        b = self.bridge
        self._patch.stop()
        try:
            class Dead:
                def write(self, s):
                    raise BrokenPipeError(32, "Broken pipe")

                def flush(self):
                    pass
            with mock.patch.object(b.sys, "stdout", Dead()):
                self.assertFalse(b._write_json({"id": 1}))
                self.assertTrue(b._stdout_closed.is_set())
                self.assertFalse(b._write_json({"id": 2}))   # no raise, dropped
        finally:
            b._stdout_closed.clear()
            self._patch.start()


class BridgeCancelRaceTests(_BridgeCase):
    """M5: a cancel arriving before the worker runs is not erased."""

    def test_cancel_before_worker_survives(self):
        b = self.bridge
        gate, seen = threading.Event(), []

        def handler(params, rid):
            gate.wait(5)
            seen.append(b._cancel_render.is_set())
            return {}
        b.STREAMING_METHODS["render"] = handler
        b._cancel_render.set()          # stale cancel from an earlier run
        t = self.route("render")
        self.assertFalse(b._cancel_render.is_set(), "main loop clears stale cancel")
        self.route("cancel")            # arrives before the worker reads it
        gate.set()
        t.join(5)
        self.assertEqual(seen, [True])

    def test_handlers_do_not_clear_cancel_flags(self):
        import inspect
        self.assertNotIn("_cancel_render.clear()", inspect.getsource(self.bridge.handle_render))
        self.assertNotIn("_cancel_reorg.clear()",
                         inspect.getsource(self.bridge.handle_reorganize_execute))


class BridgeRenderWiringTests(unittest.TestCase):
    """M10 + L4: Resolve remembered for cancel, cancelled always reported."""

    def test_render_source_wiring(self):
        import inspect
        import bridge
        src = inspect.getsource(bridge.handle_render)
        connect = src.index("connect_to_resolve()")
        self.assertLess(connect, src.index("_set_resolve(resolve)"))
        self.assertIn('"cancelled": _cancel_render.is_set()', src)
        self.assertIn("cancel_check=_cancel_render.is_set", src)


class BridgeSiblingOutputPathTests(_BridgeCase):
    """M7: sibling mode ignores a stale custom output_path."""

    def test_refresh_sibling_ignores_stale_custom_path(self):
        root = tempfile.mkdtemp(prefix="ptx_m7_")
        try:
            fx.make_braw_card(os.path.join(root, "BMD"), reel="A001")
            cards = scan_input_folder(root)
            self.bridge._state.update(cards_raw=cards, scan_path=root,
                                      output_path="/Volumes/Gone/custom")
            res = self.bridge.handle_refresh_destination(
                {"output_mode": "sibling", "output_path": "/Volumes/Gone/custom"})
            want = str(Path(cards[0].card_folder).parent)
            self.assertEqual(res["output_path"], want)
            self.assertFalse(any("not writable" in e for e in res["errors"]), res["errors"])
            # custom_root still uses the path it was given.
            out = os.path.join(root, "lucid")
            os.makedirs(out)
            res = self.bridge.handle_refresh_destination(
                {"output_mode": "custom_root", "output_path": out})
            self.assertEqual(res["output_path"], out)
        finally:
            shutil.rmtree(root, ignore_errors=True)


class BridgeLogFileTests(unittest.TestCase):
    """L5: the debug log appends and rotates; tests never open the real one."""

    def test_rotating_append_handler(self):
        import logging
        import logging.handlers
        import bridge
        if not os.environ.get("PROXY_TRANSCODER_LOG_PATH"):
            self.assertIsNone(bridge._file_handler, "unittest opened the real bridge.log")
        d = tempfile.mkdtemp(prefix="ptx_log_")
        path = os.path.join(d, "sub", "bridge.log")
        root = logging.getLogger()
        try:
            for msg in ("first run", "second run"):
                h = bridge._open_debug_log(path)
                self.assertIsInstance(h, logging.handlers.RotatingFileHandler)
                self.assertEqual(h.maxBytes, 2 * 1024 * 1024)
                logging.getLogger("bridge").warning(msg)
                root.removeHandler(h)
                h.close()
            text = Path(path).read_text()
            self.assertIn("first run", text)      # not erased by the restart
            self.assertIn("second run", text)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class RenderProjectFailureTests(EngineCase):
    """M8: no render project is an error, not an empty success."""

    def test_project_creation_failure_raises(self):
        class NoProjects(FakePM):
            def CreateProject(self, name):
                return None
        pm = NoProjects(None)
        with self.assertRaises(RuntimeError) as ctx:
            render_proxies(FakeResolveV2(pm), build_timeline_specs(self.cards), self.root)
        self.assertIn("Could not create or open Resolve project", str(ctx.exception))


class ApplyTargetDirTests(unittest.TestCase):
    """M9: TargetDir is its own call and fatal; unknown fps not sent."""

    def test_target_dir_refused_is_fatal(self):
        proj = FakeProject(refuse_keys={"TargetDir"})
        err, _ = op.apply_to_project(proj, resolved(op.default_profile()), width=1920,
                                     height=1080, fps=25, target_dir="/out/X_Proxy")
        self.assertIn("refused the output folder", err)
        self.assertEqual(proj.settings_calls, [{"TargetDir": "/out/X_Proxy"}])

    def test_target_dir_separate_and_no_zero_fps(self):
        proj = FakeProject()
        err, _ = op.apply_to_project(proj, resolved(op.default_profile()), width=1920,
                                     height=1080, fps=0, target_dir="/out/X_Proxy")
        self.assertIsNone(err)
        self.assertEqual(proj.settings_calls[0], {"TargetDir": "/out/X_Proxy"})
        self.assertNotIn("FrameRate", proj.settings)
        self.assertEqual(proj.settings["TargetDir"], "/out/X_Proxy")


class _StoppableProject(RecordingProject):
    def __init__(self, events, **kw):
        super().__init__(events, **kw)
        self.rendering = False
        self.stopped = 0

    def StartRendering(self, *a, **kw):
        self.rendering = True
        return super().StartRendering(*a, **kw)

    def StopRendering(self):
        self.stopped += 1
        self.rendering = False

    def IsRenderingInProgress(self):
        return self.rendering

    def GetRenderJobList(self):
        return []


class RenderCancelPollTests(EngineCase):
    """M10: cancel polled in the wait loop; verification only after stop."""

    def test_cancel_during_render_stops_resolve(self):
        proj = _StoppableProject(self.events)
        flag = {"cancel": False}

        def start(*a, **kw):
            proj.rendering = True
            flag["cancel"] = True        # user hits Cancel once rendering began
            return True
        proj.StartRendering = start
        _, results = self.render(proj, auto_render=True,
                                 cancel_check=lambda: flag["cancel"])
        self.assertEqual(proj.stopped, 1)
        self.assertTrue(results)

    def test_poll_exception_still_verifies_when_stopped(self):
        proj = _StoppableProject(self.events)

        def boom():
            proj.rendering = False
            raise RuntimeError("Resolve API went away")
        proj.GetRenderJobList = boom
        _, results = self.render(proj, auto_render=True)
        # Post-render verification ran (nothing was written → no verified clip).
        self.assertFalse(results[0].success)
        self.assertNotIn("still rendering", results[0].error or "")

    def test_wait_render_stopped(self):
        import resolve_backend as rb
        self.assertTrue(rb._wait_render_stopped(SimpleNamespace(
            IsRenderingInProgress=lambda: False), timeout=0.01))
        self.assertFalse(rb._wait_render_stopped(SimpleNamespace(
            IsRenderingInProgress=lambda: True), timeout=0.01, interval=0.005))


class ReadClipPropertiesCleanupTests(unittest.TestCase):
    """M11: the temp project is always removed and the user's reopened."""

    def test_exception_mid_read_still_cleans_up(self):
        import resolve_backend as rb
        calls = []

        class Item:
            def GetClipProperty(self, *a):
                raise RuntimeError("Resolve crashed mid-read")

        pool = SimpleNamespace(
            GetRootFolder=lambda: "root", SetCurrentFolder=lambda f: True,
            ImportMedia=lambda paths: [Item()],
            DeleteClips=lambda items: calls.append("delete_clips"))
        project = SimpleNamespace(GetMediaPool=lambda: pool)
        user = SimpleNamespace(GetName=lambda: "My Edit")
        pm = SimpleNamespace(
            GetCurrentProject=lambda: user,
            CreateProject=lambda name: project,
            CloseProject=lambda p: calls.append("close"),
            DeleteProject=lambda name: calls.append(("delete", name)),
            LoadProject=lambda name: calls.append(("load", name)) or True)
        resolve = SimpleNamespace(GetProjectManager=lambda: pm)
        clip = rb.MediaClip(path="/x/A001.mov", filename="A001.mov", extension=".mov",
                            card_id="A001", camera_type="X", card_folder="/x")
        with self.assertRaises(RuntimeError):
            rb.read_clip_properties(resolve, [clip])
        self.assertIn("close", calls)
        self.assertTrue(any(c[0] == "delete" and c[1].startswith("_proxy_scan_")
                            for c in calls if isinstance(c, tuple)))
        self.assertEqual(calls[-1], ("load", "My Edit"))


class _PathItem(_EventItem):
    def __init__(self, events, path):
        super().__init__(events, os.path.basename(path))
        self.path = path

    def GetClipProperty(self, key=None):
        props = {"File Path": self.path}
        return props.get(key) if key else props


class ReuseBinImportTests(EngineCase):
    """Reuse mode: clips already in the bin are reused, not 'Failed to import'."""

    def test_merge_helper_matches_by_path(self):
        import resolve_backend as rb
        paths = [c.path for c in self.card.clips]
        existing = [_PathItem([], p) for p in paths]
        bin_folder = SimpleNamespace(GetClipList=lambda: existing)
        merged = rb._merge_existing_bin_items(bin_folder, paths, [existing[0]])
        self.assertEqual(merged, existing)
        self.assertEqual(rb._merge_existing_bin_items(None, paths, []), [])

    def test_retry_in_reuse_mode_uses_bin_items(self):
        proj = self.project(name="Proxy Transcoder")
        paths = [c.path for c in self.card.clips]
        existing = [_PathItem(self.events, p) for p in paths]
        pool = proj.pool
        pool.ImportMedia = lambda p: (setattr(pool, "last_paths", list(p)) or [])
        pool.AddSubFolder = lambda root, name: SimpleNamespace(
            GetName=lambda: name, GetClipList=lambda: existing)
        pm = FakePM(proj)
        results = render_proxies(FakeResolveV2(pm), build_timeline_specs(self.cards),
                                 self.root, project_mode="reuse")
        self.assertTrue(results[0].success, results[0].error)
        self.assertNotEqual(results[0].error, "Failed to import media")


class UniqueStagingTests(EngineCase):
    """H4: same-named timelines never share a staging folder."""

    def test_staging_names_unique_per_job(self):
        a = engine._staging_dir_name("C400_F0001", 0, "/cards/A/CanonF_0001")
        b = engine._staging_dir_name("C400_F0001", 1, "/cards/B/CanonF_0001")
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith(".ptx_staging_C400_F0001_0_"))
        self.assertEqual(a, engine._staging_dir_name("C400_F0001", 0, "/cards/A/CanonF_0001"))

    def test_two_specs_same_name_same_dir_get_distinct_staging(self):
        import dataclasses
        spec = build_timeline_specs(self.cards, final_dirs=True)[0]
        twin = dataclasses.replace(spec, card_folder=spec.card_folder + "_B",
                                   clips=list(spec.clips))
        self.assertEqual(spec.timeline_name, twin.timeline_name)
        self.assertEqual(spec.proxy_dir, twin.proxy_dir)
        proj = self.project()
        self.render(proj, SUFFIX, specs=[spec, twin])
        targets = [t for t, _ in proj.queue]
        self.assertEqual(len(targets), 2)
        self.assertNotEqual(targets[0], targets[1])


class ProfilesFileShapeTests(unittest.TestCase):
    """L6: a non-list "profiles" value is a warning, not a TypeError."""

    def test_non_list_profiles(self):
        d = tempfile.mkdtemp(prefix="ptx_prof_")
        try:
            path = Path(d) / "output_profiles.json"
            for bad in ({"a": 1}, "oops", 7):
                path.write_text(json.dumps({"profiles": bad, "selected_id": "x"}))
                profiles, selected, warnings = op._load_user_profiles(path)
                self.assertEqual(profiles, [])
                self.assertEqual(selected, op.DEFAULT_PROFILE_ID)
                self.assertTrue(warnings)
        finally:
            shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------------------
# Gemini review fixes (Pass 1 + 2): bridge streaming, log path, staging
# ---------------------------------------------------------------------------

class StreamingReplyOrderTests(unittest.TestCase):
    """H2: _streaming_active is cleared BEFORE the reply goes out, so a
    request sent the moment Swift reads it is never refused as busy."""

    def test_flag_cleared_before_reply(self):
        from unittest import mock
        import bridge
        seen = []
        bridge._streaming_active.set()
        try:
            with mock.patch.object(bridge, "process_request",
                                   return_value={"id": 7, "result": {}}), \
                 mock.patch.object(bridge, "_write_json",
                                   side_effect=lambda r: seen.append(
                                       bridge._streaming_active.is_set())):
                bridge._run_streaming({"id": 7, "method": "reorganize_undo"})
        finally:
            bridge._streaming_active.clear()
        self.assertEqual(seen, [False])

    def test_flag_cleared_when_handler_raises(self):
        from unittest import mock
        import bridge
        bridge._streaming_active.set()
        with mock.patch.object(bridge, "process_request", side_effect=RuntimeError("x")), \
             mock.patch.object(bridge, "_write_json") as write:
            with self.assertRaises(RuntimeError):
                bridge._run_streaming({"id": 1, "method": "render"})
        self.assertFalse(bridge._streaming_active.is_set())
        write.assert_not_called()

    def test_undo_handler_passes_cancel_event(self):
        from unittest import mock
        import bridge
        with mock.patch.object(bridge, "undo_reorganize",
                               return_value={"success": True}) as undo, \
             mock.patch.object(bridge, "_write_json"):
            bridge.handle_reorganize_undo({"log_path": "/nonexistent/log.json"}, 3)
        self.assertIs(undo.call_args.kwargs["cancel_event"], bridge._cancel_reorg)


class BareLogFilenameTests(unittest.TestCase):
    """L14: PROXY_TRANSCODER_LOG_PATH may be a bare file name."""

    def test_bare_filename_opens_in_cwd(self):
        import logging
        import bridge
        d = tempfile.mkdtemp(prefix="ptx_log_bare_")
        cwd = os.getcwd()
        h = None
        try:
            os.chdir(d)
            h = bridge._open_debug_log("bridge_bare.log")
            self.assertIsNotNone(h)
            logging.getLogger("bridge").warning("bare name works")
            h.flush()
            self.assertIn("bare name works", Path(d, "bridge_bare.log").read_text())
        finally:
            if h is not None:
                logging.getLogger().removeHandler(h)
                h.close()
            os.chdir(cwd)
            shutil.rmtree(d, ignore_errors=True)


class FailedQueueStagingTests(EngineCase):
    """L14: a job that never gets queued leaves no empty .ptx_staging_* dir."""

    def test_add_render_job_failure_removes_staging(self):
        class NoQueue(RecordingProject):
            def AddRenderJob(self):
                return None
        proj = NoQueue(self.events)
        _, results = self.render(proj, SUFFIX)
        self.assertFalse(results[0].success)
        self.assertIn("Resolve rejected the H.264 render job at 3840×2160", results[0].error)
        leftovers = [n for n in os.listdir(self.pdir) if n.startswith(".ptx_staging_")] \
            if os.path.isdir(self.pdir) else []
        self.assertEqual(leftovers, [])
