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

    def test_original_four_unchanged_and_two_added(self):
        ids = [p.id for p in op.BUILTIN_PROFILES]
        self.assertEqual(ids[:4], ["builtin.h264-auto", "builtin.h265-auto",
                                   "builtin.prores-proxy", "builtin.prores-lt"])
        self.assertEqual(ids[4:], ["builtin.prores-proxy-1080p", "builtin.h264-1080p-proxy"])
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
        staging = Path(self.pdir) / engine._staging_dir_name(r.timeline_name)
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
        self.assertFalse(Path(self.pdir, engine._staging_dir_name(r.timeline_name)).exists())

    def test_stale_staging_files_are_cleared_before_render(self):
        spec = build_timeline_specs(self.cards)[0]
        staging = Path(self.pdir) / engine._staging_dir_name(spec.timeline_name)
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
        staging = Path(self.pdir) / engine._staging_dir_name(r.timeline_name)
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


if __name__ == "__main__":
    unittest.main()
