"""
v2 Phase 2: camera detection, local media probe, fast destination refresh,
card selection and the flexible reorg engine.

What has to hold:

  * DJI / Panasonic / GoPro / Nikon / Atomos are recognized from QuickTime
    header text, P2 structure, .nev, and (weakly) filenames — a brand without a
    model, or a filename alone, never auto-routes (generic label → review), and
    an Apple-device file is never claimed by them.
  * GoPro .LRV / DJI .LRF in-camera proxies are skipped visibly, never count as
    unclassified media, and still block audio/photo walk-ups (they are video).
  * A real video no detector claims becomes an "Unidentified" card: it can be
    proxied, but reorganize never moves it until the user names the camera.
    classify_media_file itself stays pure (None).
  * Audit residuals #57 (stripped Sony header), #38 (stills inside a video
    card), #30 (MP3 mirror across midnight) are closed.
  * media_probe reads size / fps / duration / codec / audio from the header
    only, and never raises on junk.
  * refresh_destination recomputes destination state without Resolve;
    preflight caches Resolve reads; selection and force_rerender reach the
    estimate and the render plan, with proxy subfolders computed over ALL cards.
  * folder_template layouts, and per-card label/date overrides on any card.

No real media, no real Resolve.
"""

import json
import os
import shutil
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401  — bootstraps sys.path to the PythonBridge dir
import detectors
import media_probe
import resolve_proxy_transcode as engine
from detectors import classify_media_file, in_camera_proxy_reason
from resolve_proxy_transcode import (
    GENERIC_ECOSYSTEM_LABELS,
    VIDEO_EXTENSIONS,
    build_reorganize_plan,
    derive_proxy_dir,
    prepare_render,
    scan_input_folder,
)
from tests import fixtures as fx


# ---------------------------------------------------------------------------
# QuickTime builders
# ---------------------------------------------------------------------------

def atom(kind, body=b""):
    return struct.pack(">I", 8 + len(body)) + kind + body


def full(kind, body, version=0):
    return atom(kind, bytes([version, 0, 0, 0]) + body)


def qt_text(kind, text):
    """A QuickTime international-text udta atom (©mak / ©mod style)."""
    data = text.encode("latin-1")
    return atom(kind, struct.pack(">HH", len(data), 0) + data)


def video_trak(width=1920, height=1080, timescale=24000, delta=1001, samples=240,
               fourcc=b"avc1", mdhd_v1=False, handler_name=b""):
    dur = delta * samples
    tkhd = full(b"tkhd", struct.pack(">IIIII", 0, 0, 1, 0, dur) + b"\0" * 8 + b"\0" * 8
                + b"\0" * 36 + struct.pack(">II", width << 16, height << 16))
    if mdhd_v1:
        mdhd = full(b"mdhd", struct.pack(">QQIQ", 0, 0, timescale, dur) + b"\0\0\0\0", version=1)
    else:
        mdhd = full(b"mdhd", struct.pack(">IIII", 0, 0, timescale, dur) + b"\0\0\0\0")
    hdlr = full(b"hdlr", b"mhlr" + b"vide" + b"\0" * 12 + handler_name)
    entry_body = (b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 16
                  + struct.pack(">HH", width, height) + b"\0" * 50)
    entry = struct.pack(">I", 8 + len(entry_body)) + fourcc + entry_body
    stsd = full(b"stsd", struct.pack(">I", 1) + entry)
    stts = full(b"stts", struct.pack(">I", 1) + struct.pack(">II", samples, delta))
    stbl = atom(b"stbl", stsd + stts)
    minf = atom(b"minf", stbl)
    return atom(b"trak", tkhd + atom(b"mdia", mdhd + hdlr + minf))


def movie_bytes(udta=b"", traks=None, sound_channels=(), meta=b""):
    traks = [video_trak()] if traks is None else traks
    body = atom(b"mvhd", b"\0" * 100) + b"".join(traks)
    for ch in sound_channels:
        body += fx._qt_sound_trak(10.0, ch)
    if udta:
        body += atom(b"udta", udta)
    body += meta
    return (atom(b"ftyp", b"qt  \0\0\x02\0qt  ") + atom(b"mdat", b"\0" * 4096)
            + atom(b"moov", body))


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


def _real(p):
    return os.path.realpath(str(p))


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_v2p2_")
        self.job = os.path.join(self.root, "ado_5982_paypal")
        os.makedirs(self.job)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)


# ===========================================================================
# 1. New brand detectors
# ===========================================================================

class RegistryTests(unittest.TestCase):
    def test_new_detectors_registered(self):
        names = {type(d).__name__ for d in detectors.DETECTORS}
        for n in ("DJIDetector", "PanasonicDetector", "GoProDetector",
                  "NikonDetector", "AtomosDetector"):
            self.assertIn(n, names)
        for eco in ("DJI", "Panasonic", "GoPro", "Nikon", "Atomos"):
            self.assertIn(eco, detectors._DETECTOR_MAP)
            self.assertIn(eco, GENERIC_ECOSYSTEM_LABELS)
        self.assertIn("Unidentified", GENERIC_ECOSYSTEM_LABELS)
        self.assertIn(".nev", VIDEO_EXTENSIONS)

    def test_model_maps_longest_first_safe(self):
        # A shorter key must never win over a longer model.
        self.assertEqual(detectors._match_model_map("DJI Mavic 3 Pro", detectors.DJIDetector.MODEL_MAP),
                         "Mavic 3 Pro")
        self.assertEqual(detectors._match_model_map("DC-S5M2X", detectors.PanasonicDetector.MODEL_MAP),
                         "S5IIX")
        self.assertEqual(detectors._match_model_map("NIKON Z fc", detectors.NikonDetector.MODEL_MAP),
                         "Zfc")
        self.assertEqual(detectors._match_model_map("Air 3S", detectors.DJIDetector.MODEL_MAP), "Air 3S")


class DJITests(TempDirCase):
    def test_header_marker_and_model_is_strong(self):
        p = write(os.path.join(self.job, "Drone", "DJI_0001.MP4"),
                  movie_bytes(udta=qt_text(b"\xa9mak", "DJI") + qt_text(b"\xa9mod", "Mavic 3 Pro")))
        r = classify_media_file(p, {})
        self.assertEqual(r.camera_type, "DJI")
        self.assertEqual(r.camera_label, "Mavic 3 Pro")
        self.assertEqual(r.confidence, "strong")

    def test_filename_only_is_inferred_and_reviewed(self):
        p = write(os.path.join(self.job, "Drone", "DJI_20240512143012_0001_D.MP4"), b"\0" * 9000)
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label, r.confidence), ("DJI", "DJI", "inferred"))
        card = scan_input_folder(self.job)[0]
        self.assertTrue(card.needs_review)

    def test_filename_plus_telemetry_srt_is_strong_but_generic(self):
        p = write(os.path.join(self.job, "Drone", "DJI_0002.MP4"), b"\0" * 9000)
        with open(os.path.join(self.job, "Drone", "DJI_0002.SRT"), "w") as f:
            f.write("1\n00:00:00,000 --> 00:00:00,033\nFrameCnt: 1, DiffTime: 33ms\n[iso : 100]\n")
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.confidence), ("DJI", "strong"))
        # Still no model → generic label → review, never auto-routed.
        self.assertTrue(scan_input_folder(self.job)[0].needs_review)

    def test_apple_device_file_not_claimed(self):
        data = fx.make_quicktime_movie_bytes(model="iPhone 15 Pro",
                                             extra_keys=(("com.dji.note", "DJI Osmo"),))
        p = write(os.path.join(self.job, "Phone", "IMG_0001.MOV"), data)
        r = classify_media_file(p, {})
        self.assertEqual(r.camera_type, "Apple")
        self.assertFalse(any(e.camera_type == "DJI" for e in r.evidence))

    def test_resolve_evidence_refines_generic(self):
        r = detectors.CameraDetectionResult("DJI", "DJI", "inferred")
        self.assertTrue(detectors.add_resolve_evidence("DJI Mini 4 Pro", r))
        self.assertEqual(r.camera_label, "Mini 4 Pro")


class PanasonicTests(TempDirCase):
    def test_pana_udta_model(self):
        p = write(os.path.join(self.job, "GH6", "P1000123.MOV"),
                  movie_bytes(udta=atom(b"PANA", b"Panasonic\0DC-GH6\0" + b"\0" * 32)))
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label, r.confidence), ("Panasonic", "GH6", "strong"))

    def test_lumix_brand_without_model_is_generic(self):
        p = write(os.path.join(self.job, "Cam", "P1000124.MOV"),
                  movie_bytes(udta=qt_text(b"\xa9mak", "LUMIX")))
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label), ("Panasonic", "Panasonic"))

    def test_p2_structure_with_clip_xml(self):
        card = os.path.join(self.job, "P2_CARD1")
        p = write(os.path.join(card, "CONTENTS", "VIDEO", "0001AB.MXF"), b"\x06\x0e\x2b\x34" + b"\0" * 9000)
        write(os.path.join(card, "CONTENTS", "CLIP", "0001AB.XML"),
              b"<P2Main><ClipContent><Device><Manufacturer>Panasonic</Manufacturer>"
              b"<Model>AJ-PX270</Model></Device></ClipContent></P2Main>")
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label), ("Panasonic", "AJ-PX270"))


class GoProTests(TempDirCase):
    def test_handler_name_and_hero_model(self):
        trak = video_trak(handler_name=b"\x09GoPro AVC")
        p = write(os.path.join(self.job, "GoPro", "GX010001.MP4"),
                  movie_bytes(traks=[trak], udta=qt_text(b"\xa9mod", "HERO12 Black")))
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label, r.confidence), ("GoPro", "HERO12", "strong"))

    def test_firmware_atom_names_body(self):
        p = write(os.path.join(self.job, "GoPro", "GX010002.MP4"),
                  movie_bytes(udta=atom(b"FIRM", b"H22.01.02.01.00")))
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label), ("GoPro", "HERO11"))

    def test_filename_only_inferred(self):
        p = write(os.path.join(self.job, "GoPro", "GH010003.MP4"), b"\0" * 9000)
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.confidence), ("GoPro", "inferred"))


class NikonTests(TempDirCase):
    def test_nev_is_definitive(self):
        p = write(os.path.join(self.job, "Z8", "DSC_0001.NEV"), b"\0" * 9000)
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.confidence), ("Nikon", "definitive"))
        # No model → generic → review.
        self.assertTrue(scan_input_folder(self.job)[0].needs_review)

    def test_mov_with_nikon_model(self):
        p = write(os.path.join(self.job, "Z8", "DSC_0002.MOV"),
                  movie_bytes(udta=atom(b"NCDT", b"NIKON CORPORATION\0NIKON Z 8\0")))
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label, r.confidence), ("Nikon", "Z8", "strong"))

    def test_z6iii_exif_spelling(self):
        p = write(os.path.join(self.job, "Z6", "DSC_0003.MOV"),
                  movie_bytes(udta=atom(b"NCDT", b"NIKON CORPORATION\0NIKON Z6_3\0")))
        self.assertEqual(classify_media_file(p, {}).camera_label, "Z6III")


class AtomosTests(TempDirCase):
    def test_ninja_marker(self):
        p = write(os.path.join(self.job, "Ninja", "AtomosNinja_0001.MOV"),
                  movie_bytes(udta=qt_text(b"\xa9mak", "ATOMOS") + qt_text(b"\xa9mod", "Ninja V")))
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label, r.confidence), ("Atomos", "Ninja V", "strong"))

    def test_stands_down_on_blackmagic_file(self):
        data = (atom(b"ftyp", b"qt  \0\0\x02\0qt  ") + atom(b"free", b"blackmagic-design")
                + movie_bytes(udta=qt_text(b"\xa9mod", "Ninja V"))[20:])
        p = write(os.path.join(self.job, "BM", "A001C001.mov"), data)
        r = classify_media_file(p, {})
        self.assertFalse(any(e.camera_type == "Atomos" for e in (r.evidence if r else [])))

    def test_plain_qt_with_no_markers_unclaimed(self):
        p = write(os.path.join(self.job, "Plain", "clip.mov"), movie_bytes())
        self.assertIsNone(classify_media_file(p, {}))


# ===========================================================================
# 2. In-camera .LRV / .LRF proxies
# ===========================================================================

class LowResProxyTests(TempDirCase):
    def test_reason(self):
        self.assertIn("GoPro", in_camera_proxy_reason("/x/GL010001.LRV"))
        self.assertIn("DJI", in_camera_proxy_reason("/x/DJI_0001.LRF"))
        self.assertEqual(detectors.in_camera_proxy_source_stem("/x/GL010001.LRV"), "GX010001")

    def test_scan_skips_and_records(self):
        folder = os.path.join(self.job, "GoPro")
        trak = video_trak(handler_name=b"\x09GoPro AVC")
        write(os.path.join(folder, "GX010001.MP4"), movie_bytes(traks=[trak]))
        write(os.path.join(folder, "GL010001.LRV"), movie_bytes())
        write(os.path.join(folder, "DJI_0001.LRF"), b"\0" * 9000)
        cards = scan_input_folder(self.job)
        names = [c.filename for card in cards for c in card.clips]
        self.assertEqual(names, ["GX010001.MP4"])
        skipped = engine.get_scan_in_camera_proxies()
        self.assertEqual(sum(s["count"] for s in skipped), 2)

    def test_not_unclassified_and_blocks_audio_walkup(self):
        self.assertEqual(engine._file_purity_class("GL010001.LRV", engine.AUDIO_EXTENSIONS),
                         engine._PURITY_VIDEO)
        reel = os.path.join(self.job, "A001")
        write(os.path.join(reel, "GL010001.LRV"), b"\0" * 9000)
        fx.drop_stray_wav(reel)
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        for m in plan.moves:
            self.assertFalse(_real(reel).startswith(_real(m.source)) and m.media_type == "audio",
                             "audio walk-up engulfed a folder holding an .LRV proxy")
        self.assertFalse(any("unclassified" in b.get("reason", "") and _real(b["source"]) == _real(reel)
                             for b in plan.blocked))


# ===========================================================================
# 3. Catch-all unidentified video
# ===========================================================================

class UnidentifiedVideoTests(TempDirCase):
    def _plain(self, folder="Clips", name="clip_0001.mov", data=None):
        return write(os.path.join(self.job, folder, name), data or movie_bytes())

    def test_classifier_stays_pure(self):
        self.assertIsNone(classify_media_file(self._plain(), {}))

    def test_scan_makes_reviewable_card(self):
        self._plain()
        self._plain(name="clip_0002.mov")
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 1, "one card per folder of unidentified clips")
        card = cards[0]
        self.assertEqual((card.camera_type, card.camera_label), ("Unknown", "Unidentified"))
        self.assertEqual(card.detection.confidence, "unresolved")
        self.assertTrue(card.needs_review)
        self.assertEqual(card.review_reason, "unidentified-camera")
        self.assertEqual(card.clip_count, 2)

    def test_proxy_dir_is_folder_proxy_sibling(self):
        folder = os.path.dirname(self._plain())
        card = scan_input_folder(self.job)[0]
        self.assertEqual(_real(derive_proxy_dir(card)), _real(folder + "_Proxy"))
        custom = os.path.join(self.root, "out")
        self.assertEqual(_real(derive_proxy_dir(card, "custom_root", custom)),
                         _real(os.path.join(custom, "Clips_Proxy")))

    def test_reorg_never_moves_until_assigned(self):
        folder = os.path.dirname(self._plain())
        fx.drop_stray_wav(folder)
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        self.assertEqual(plan.moves, [], "unidentified video (or its wav) was moved")
        self.assertEqual([i["source"] for i in plan.needs_review], [cards[0].card_folder])
        self.assertEqual(plan.needs_review[0]["review_reason"], "unidentified-camera")

        plan = build_reorganize_plan(self.job, cards, assignments=[
            {"source": cards[0].card_folder, "camera_label": "FX3 B-cam", "date": "20260203"}])
        self.assertEqual(len(plan.moves), 1)
        self.assertIn(os.path.join("20260203", "Videos", "FX3_B-cam"), plan.moves[0].destination)

    def test_dng_outside_dcim_not_a_clip(self):
        fx.make_cinemadng_sequence(self.job)
        self.assertEqual(scan_input_folder(self.job), [])
        plan = build_reorganize_plan(self.job, [])
        self.assertTrue(any("dng" in b["reason"] for b in plan.blocked))

    def test_stray_clip_inside_card_rides_along(self):
        card = fx.make_braw_card(self.job, reel="A001")
        write(os.path.join(card, "stray.mov"), movie_bytes())
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 2)
        plan = build_reorganize_plan(self.job, cards)
        self.assertEqual(plan.needs_review, [])
        self.assertEqual([_real(m.source) for m in plan.moves], [_real(card)])
        self.assertTrue(any("unidentified clip" in w for w in plan.warnings))

    def test_folder_holding_other_cards_is_blocked(self):
        fx.make_braw_card(self.job, reel="A001")
        self._plain(folder=".", name="loose.mov")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards, assignments=[
            {"source": c.card_folder, "camera_label": "Mystery"} for c in cards
            if c.camera_label == "Unidentified"])
        blocked = [b for b in plan.blocked if b["reason"].startswith("unidentified-video")]
        self.assertEqual(len(blocked), 1)
        self.assertFalse(any(_real(m.source) == _real(self.job) for m in plan.moves))


# ===========================================================================
# 4. Audit residuals #57, #38, #30
# ===========================================================================

class ResidualTests(TempDirCase):
    def test_57_stripped_sony_header_without_mediapro(self):
        folder = os.path.join(self.job, "C001_offload", "Clip")
        p = write(os.path.join(folder, "C0001.MP4"),
                  b"\0\0\0\x18ftypXAVC" + b"\0" * 2000 + b"ILME-FX6" + b"\0" * 2000)
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label, r.confidence), ("Sony", "FX6", "strong"))

    def test_57_mediapro_without_model_uses_header(self):
        card = fx.make_stripped_sony_mediapro_card(self.job, model=None, ext=".mp4")
        clip = next(Path(card).glob("*.mp4"))
        with open(clip, "ab") as f:
            f.write(b"PXW-FX9" + b"\0" * 64)
        r = classify_media_file(str(clip), {})
        self.assertEqual((r.camera_type, r.camera_label), ("Sony", "FX9"))

    def test_38_stills_inside_video_card_never_overlap(self):
        card = fx.make_braw_card(self.job, reel="A001")
        write(os.path.join(card, "stills", "IMG_0001.CR2"), b"\xff\xd8\xff" + b"\0" * 4096)
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        video_srcs = [_real(m.source) for m in plan.moves if m.media_type == "video"]
        self.assertEqual(video_srcs, [_real(card)])
        for m in plan.moves:
            if m.media_type == "photo":
                src = _real(m.source)
                for v in video_srcs:
                    self.assertFalse(src == v or src.startswith(v + os.sep) or v.startswith(src + os.sep),
                                     f"photo move {src} overlaps video move {v}")

    def test_38_photo_root_containing_video_card_scopes_down(self):
        # DCIM holds a LUMIX video folder and a separate stills folder.
        dcim = os.path.join(self.job, "SD1", "DCIM")
        write(os.path.join(dcim, "100_PANA", "P1000001.MOV"),
              movie_bytes(udta=atom(b"PANA", b"Panasonic\0DC-GH6\0")))
        write(os.path.join(dcim, "101CANON", "IMG_0001.CR2"), b"\xff\xd8\xff" + b"\0" * 4096)
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        photo = [_real(m.source) for m in plan.moves if m.media_type == "photo"]
        self.assertEqual(photo, [_real(os.path.join(dcim, "101CANON"))])

    def _wav_and_mp3(self, mp3_date, stems):
        fx.make_audio_card_custom_stems(self.job, recorder="833", roll="Sound Roll 001",
                                        date_folder="2026_02_03",
                                        stems=("T001_S01", "T002_S01"))
        return fx.make_mp3_companion_matching(self.job, date_folder=mp3_date, stems=stems)

    def test_30_mp3_mirror_across_midnight(self):
        mp3 = self._wav_and_mp3("2026_02_04", ("T001_S01", "T002_S01"))
        plan = build_reorganize_plan(self.job, [])
        mv = [m for m in plan.moves if _real(m.source) == _real(mp3)]
        self.assertEqual(len(mv), 1)
        self.assertEqual(mv[0].camera_model, "833")
        self.assertEqual(mv[0].date, "20260203")
        self.assertTrue(mv[0].destination.endswith(os.path.join("20260203", "Audio", "833", "833 MP3")))

    def test_30_no_stem_overlap_stays_unknown(self):
        mp3 = self._wav_and_mp3("2026_02_04", ("X999",))
        plan = build_reorganize_plan(self.job, [])
        mv = [m for m in plan.moves if _real(m.source) == _real(mp3)]
        self.assertEqual(mv[0].camera_model, "Unknown_Recorder")

    def test_30_two_days_away_not_matched(self):
        mp3 = self._wav_and_mp3("2026_02_05", ("T001_S01", "T002_S01"))
        plan = build_reorganize_plan(self.job, [])
        mv = [m for m in plan.moves if _real(m.source) == _real(mp3)]
        self.assertEqual(mv[0].camera_model, "Unknown_Recorder")


# ===========================================================================
# 5. media_probe
# ===========================================================================

class MediaProbeTests(TempDirCase):
    def test_h264_with_mono_tracks(self):
        p = write(os.path.join(self.root, "a.mov"), movie_bytes(sound_channels=(1, 1)))
        m = media_probe.probe_media_metadata(p)
        self.assertEqual((m.width, m.height, m.codec, m.fps, m.audio_channels),
                         (1920, 1080, "H.264", 23.976, 2))
        self.assertAlmostEqual(m.duration_sec, 240 * 1001 / 24000, places=3)

    def test_prores_mdhd_v1_25fps(self):
        trak = video_trak(3840, 2160, timescale=25, delta=1, samples=250, fourcc=b"apch", mdhd_v1=True)
        p = write(os.path.join(self.root, "b.mov"), movie_bytes(traks=[trak], sound_channels=(2,)))
        m = media_probe.probe_media_metadata(p)
        self.assertEqual((m.width, m.height, m.codec, m.fps, m.audio_channels),
                         (3840, 2160, "ProRes 422 HQ", 25.0, 2))
        self.assertAlmostEqual(m.duration_sec, 10.0)

    def test_codec_names(self):
        for fourcc, name in ((b"hvc1", "H.265"), (b"apco", "ProRes 422 Proxy"),
                             (b"ap4x", "ProRes 4444 XQ"), (b"AVdn", "DNxHD/HR"), (b"zzzz", "zzzz")):
            p = write(os.path.join(self.root, fourcc.decode() + ".mp4"),
                      movie_bytes(traks=[video_trak(fourcc=fourcc)]))
            self.assertEqual(media_probe.probe_media_metadata(p).codec, name)

    def test_no_audio_track_is_zero_channels(self):
        p = write(os.path.join(self.root, "c.mp4"), movie_bytes())
        self.assertEqual(media_probe.probe_media_metadata(p).audio_channels, 0)

    def test_junk_never_raises(self):
        cases = {"tiny.mov": b"\0\0", "zeros.mov": b"\0" * 9000,
                 "garbage.mp4": os.urandom(5000),
                 "cut.mov": movie_bytes(sound_channels=(2,))[:300]}
        for name, data in cases.items():
            p = write(os.path.join(self.root, name), data)
            media_probe.probe_media_metadata(p)  # must not raise
        self.assertIsNone(media_probe.probe_media_metadata(os.path.join(self.root, "tiny.mov")))
        self.assertIsNone(media_probe.probe_media_metadata(os.path.join(self.root, "nope.mov")))
        self.assertIsNone(media_probe.probe_media_metadata(write(os.path.join(self.root, "x.mxf"), b"\0" * 100)))

    def test_scan_prepopulates_clip_metadata(self):
        write(os.path.join(self.job, "Clips", "clip.mov"), movie_bytes(sound_channels=(1, 1, 1, 1)))
        write(os.path.join(self.job, "Stub", "stub.mov"), b"\0" * 9000)
        cards = {Path(c.card_folder).name: c for c in scan_input_folder(self.job)}
        clip = cards["Clips"].clips[0]
        self.assertEqual((clip.width, clip.height, clip.fps, clip.codec, clip.audio_channels),
                         (1920, 1080, 23.976, "H.264", 4))
        self.assertIsNotNone(clip.duration_sec)
        stub = cards["Stub"].clips[0]
        self.assertEqual((stub.width, stub.fps, stub.codec, stub.duration_sec), (None, None, None, None))


# ===========================================================================
# 6. Bridge: refresh_destination, selection, force_rerender, preflight cache
# ===========================================================================

PREFLIGHT_KEYS = {"passed", "warnings", "errors", "space_error", "profile_check",
                  "total_clips", "clips_to_render", "clips_proxied", "total_cards",
                  "estimated_size_gb", "available_size_gb", "camera_summary", "cards",
                  "output_path", "skipped_cards"}


class _FakePM:
    def GetCurrentProject(self):
        return None


class _FakeResolve:
    def GetProjectManager(self):
        return _FakePM()

    def GetVersionString(self):
        return "fake"


class BridgeTests(TempDirCase):
    def setUp(self):
        super().setUp()
        import bridge
        self.bridge = bridge
        self._saved = dict(bridge._state)
        # Two cards: CamA fully proxied, CamB not.
        self.cam_a = os.path.join(self.job, "CamA")
        self.cam_b = os.path.join(self.job, "CamB")
        data = movie_bytes(traks=[video_trak(timescale=24, delta=1, samples=240)])
        for folder in (self.cam_a, self.cam_b):
            for stem in ("clip_01", "clip_02"):
                write(os.path.join(folder, stem + ".mov"), data)
        for stem in ("clip_01", "clip_02"):
            fx.write_proxy_file(self.cam_a + "_Proxy", stem, duration_sec=10.0)
        bridge._state.clear()
        bridge._state.update(cards_raw=scan_input_folder(self.job), output_path=self.job,
                             resolve=None)

    def tearDown(self):
        self.bridge._state.clear()
        self.bridge._state.update(self._saved)
        super().tearDown()

    def _no_resolve(self):
        boom = AssertionError("Resolve must not be touched")
        return [mock.patch.object(self.bridge, "read_clip_properties", side_effect=boom),
                mock.patch.object(self.bridge, "connect_to_resolve", side_effect=boom),
                mock.patch.object(engine, "read_clip_properties", side_effect=boom)]

    def _refresh(self, **params):
        patches = self._no_resolve()
        for p in patches:
            p.start()
        try:
            return self.bridge.handle_refresh_destination(
                {"output_mode": "sibling", "output_path": self.job, **params})
        finally:
            for p in patches:
                p.stop()

    def test_registered(self):
        self.assertIs(self.bridge.METHODS["refresh_destination"],
                      self.bridge.handle_refresh_destination)

    def test_refresh_shape_and_no_resolve(self):
        res = self._refresh()
        self.assertTrue(PREFLIGHT_KEYS <= set(res), PREFLIGHT_KEYS - set(res))
        json.dumps(res)  # JSON-safe
        self.assertEqual(res["clips_to_render"], 2)
        self.assertEqual(res["clips_proxied"], 2)
        self.assertEqual([s["card_id"] for s in res["skipped_cards"]], ["CAMA"])
        self.assertGreater(res["estimated_size_gb"], 0)

    def test_refresh_selection_and_force(self):
        self.assertEqual(self._refresh(selected_sources=[self.cam_a])["clips_to_render"], 0)
        self.assertEqual(self._refresh(selected_sources=[self.cam_b])["clips_to_render"], 2)
        forced = self._refresh(force_rerender=True)
        self.assertEqual(forced["clips_to_render"], 4)
        self.assertEqual(forced["skipped_cards"], [])
        self.assertEqual(self._refresh(selected_sources=[self.cam_a],
                                       force_rerender=True)["clips_to_render"], 2)
        none = self._refresh(selected_sources=[])
        self.assertEqual(none["clips_to_render"], 0)
        self.assertIn("No cards are selected for rendering", none["errors"])

    def test_refresh_custom_root_sees_no_proxies(self):
        out = os.path.join(self.root, "lucid")
        os.makedirs(out)
        res = self._refresh(output_mode="custom_root", output_base=out)
        self.assertEqual(res["clips_to_render"], 4)

    def test_selection_remembered_for_profile_check(self):
        self._refresh(selected_sources=[self.cam_b])
        _check, gb_b, _ = self.bridge._profile_check_and_estimate(
            self.bridge.profiles_mod.default_profile(), None)
        self._refresh(selected_sources=None, force_rerender=True)
        _check, gb_all, _ = self.bridge._profile_check_and_estimate(
            self.bridge.profiles_mod.default_profile(), None)
        self.assertAlmostEqual(gb_all, 2 * gb_b, places=4)

    def test_preflight_caches_resolve_reads(self):
        calls = []

        def fake_read(resolve, clips):
            calls.append([c.path for c in clips])
            for c in clips:
                c.resolve_props_read = True
                c.width, c.height = 4096, 2160
            return clips

        with mock.patch.object(self.bridge, "connect_to_resolve", return_value=_FakeResolve()), \
                mock.patch.object(self.bridge, "read_clip_properties", side_effect=fake_read):
            self.bridge.handle_preflight({"output_path": self.job})
            self.assertEqual(len(calls[0]), 4)
            # Rescan: new clip objects, same files → nothing re-imported.
            self.bridge._state["cards_raw"] = scan_input_folder(self.job)
            res = self.bridge.handle_preflight({"output_path": self.job})
            self.assertEqual(len(calls), 1, "unchanged clips were re-imported")
            self.assertTrue(all(c["resolution"] == "4096x2160"
                                for card in res["cards"] for c in card["clips"]))
            # A changed file is read again, alone.
            changed = os.path.join(self.cam_b, "clip_02.mov")
            with open(changed, "ab") as f:
                f.write(b"\0" * 16)
            self.bridge.handle_preflight({"output_path": self.job})
            self.assertEqual(calls[-1], [changed])

    def test_render_threads_selection_into_prepare_render(self):
        src = Path(self.bridge.__file__).read_text()
        call = src[src.index("proxy_mod.prepare_render("):]
        call = call[:call.index(")\n")]
        self.assertIn("selected_sources=selected_sources", call)
        self.assertIn("force_rerender=force_rerender", call)


class PrepareRenderSelectionTests(TempDirCase):
    def setUp(self):
        super().setUp()
        data = movie_bytes(traks=[video_trak(timescale=24, delta=1, samples=240)])
        # Two folders whose clips share names → collision subfolders.
        self.a = os.path.join(self.job, "A", "Clips")
        self.b = os.path.join(self.job, "B", "Clips")
        for folder in (self.a, self.b):
            write(os.path.join(folder, "clip_01.mov"), data)
        self.cards = scan_input_folder(self.job)

    def _dirs(self, specs):
        return {s.card_folder: s.proxy_dir for s in specs}

    def test_subfolders_stable_under_selection(self):
        full = prepare_render(self.cards, self.job, "custom_root", os.path.join(self.root, "out"))
        only_b = prepare_render(self.cards, self.job, "custom_root", os.path.join(self.root, "out"),
                                selected_sources=[self.b])
        self.assertEqual(len(full.specs), 2)
        self.assertEqual(len(only_b.specs), 1)
        self.assertEqual(self._dirs(only_b.specs)[self.b], self._dirs(full.specs)[self.b])

    def test_force_rerender_keeps_usable_proxies(self):
        plan = prepare_render(self.cards, self.job)
        proxy_dir = plan.specs[0].proxy_dir
        card_folder = plan.specs[0].card_folder
        proxy = fx.write_proxy_file(proxy_dir, "clip_01", duration_sec=10.0)
        normal = prepare_render(self.cards, self.job, selected_sources=[card_folder])
        self.assertEqual(normal.clips_to_render, 0)
        forced = prepare_render(self.cards, self.job, selected_sources=[card_folder],
                                force_rerender=True)
        self.assertEqual(forced.clips_to_render, 1)
        self.assertEqual(forced.clips_already_done, 0)
        self.assertTrue(os.path.exists(proxy), "a usable proxy was deleted before re-render")


# ===========================================================================
# 7. Flexible reorganization
# ===========================================================================

class ReorgTemplateTests(TempDirCase):
    def setUp(self):
        super().setUp()
        self.card = fx.make_braw_card(self.job, reel="A001")
        os.makedirs(self.card + "_Reports")
        self.cards = scan_input_folder(self.job)
        self.dated = [{"source": self.card, "date": "2026-02-03"}]

    def _video_move(self, plan):
        return next(m for m in plan.moves if _real(m.source) == _real(self.card))

    def test_standard_unchanged(self):
        plan = build_reorganize_plan(self.job, self.cards, assignments=self.dated)
        self.assertEqual(self._video_move(plan).destination,
                         os.path.join(plan.root_path, "20260203", "Videos", "URSA_Cine_12K_LF", "A001"))

    def test_date_only(self):
        plan = build_reorganize_plan(self.job, self.cards, assignments=self.dated,
                                     folder_template="date_only")
        self.assertEqual(_real(plan.root_path), _real(self.job))
        self.assertEqual(_real(self._video_move(plan).destination),
                         _real(os.path.join(self.job, "20260203", "Videos", "URSA_Cine_12K_LF", "A001")))

    def test_camera_first(self):
        plan = build_reorganize_plan(self.job, self.cards, assignments=self.dated,
                                     folder_template="camera_first")
        self.assertEqual(self._video_move(plan).destination,
                         os.path.join(plan.root_path, "URSA_Cine_12K_LF", "20260203", "A001"))
        reports = next(m for m in plan.moves if m.source.endswith("_Reports"))
        self.assertEqual(reports.destination,
                         os.path.join(plan.root_path, "URSA_Cine_12K_LF", "20260203", "A001_Reports"))

    def test_camera_first_audio(self):
        fx.make_audio_card(self.job, recorder="833", roll="Sound Roll 001", date_folder="2026_02_03")
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job),
                                     folder_template="camera_first")
        audio = [m for m in plan.moves if m.media_type == "audio"]
        self.assertTrue(audio)
        self.assertIn(os.path.join("Audio", "833", "20260203"), audio[0].destination)

    def test_unknown_template_raises(self):
        with self.assertRaises(ValueError):
            build_reorganize_plan(self.job, self.cards, folder_template="by_vibes")

    def test_date_override_moves_card_and_reports(self):
        plan = build_reorganize_plan(self.job, self.cards, assignments=[
            {"source": self.card, "date": "20250704"}])
        for m in plan.moves:
            self.assertEqual(m.date, "20250704")
            self.assertIn(os.sep + "20250704" + os.sep, m.destination)

    def test_invalid_date_blocks(self):
        plan = build_reorganize_plan(self.job, self.cards, assignments=[
            {"source": self.card, "date": "2026-13-45"}])
        self.assertEqual(plan.moves, [])
        self.assertTrue(any(b["reason"].startswith("invalid-date-override") for b in plan.blocked))
        with self.assertRaises(ValueError):
            engine.parse_date_override("1999-01-01")
        self.assertEqual(engine.parse_date_override("2026_02_03"), "20260203")

    def test_label_override_on_confident_card(self):
        self.assertFalse(self.cards[0].needs_review)
        plan = build_reorganize_plan(self.job, self.cards, assignments=[
            {"source": self.card, "camera_label": "URSA A-cam/../x", "date": "20260203"}])
        dest = self._video_move(plan).destination
        self.assertIn(os.path.join("Videos", "URSA_A-camx", "A001"), dest)

    def test_date_only_assignment_does_not_clear_review(self):
        folder = os.path.join(self.job, "Mystery")
        write(os.path.join(folder, "clip.mov"), movie_bytes())
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards, assignments=[
            {"source": folder, "date": "20260203"}])
        self.assertEqual([_real(i["source"]) for i in plan.needs_review], [_real(folder)])

    def test_audio_folder_override(self):
        roll = fx.make_audio_card(self.job, recorder="833", roll="Sound Roll 001",
                                  date_folder="2026_02_03")
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        src = next(m.source for m in plan.moves if m.media_type == "audio")
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job), assignments=[
            {"source": src, "camera_label": "Scorpio", "date": "20260204"}])
        mv = next(m for m in plan.moves if m.source == src)
        self.assertEqual((mv.camera_model, mv.date), ("Scorpio", "20260204"))
        self.assertTrue(_real(roll))

    def test_bridge_persists_template(self):
        import bridge
        saved = dict(bridge._state)
        try:
            bridge._state["cards_raw"] = self.cards
            res = bridge.handle_reorganize_plan({"path": self.job, "folder_template": "camera_first",
                                                 "assignments": self.dated})
            self.assertEqual(res["folder_template"], "camera_first")
            self.assertEqual(bridge._state["reorg_folder_template"], "camera_first")
            with self.assertRaises(ValueError):
                bridge.handle_reorganize_plan({"path": self.job, "folder_template": "nope"})
        finally:
            bridge._state.clear()
            bridge._state.update(saved)


if __name__ == "__main__":
    unittest.main()
