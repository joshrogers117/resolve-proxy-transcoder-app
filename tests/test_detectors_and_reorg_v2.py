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



# ===========================================================================
# 8. Phase 3 review fixes (C1, H1, M1-M5, L1)
# ===========================================================================

MXF = b"\x06\x0e\x2b\x34" + b"\0" * 9000


class P2CardTests(TempDirCase):
    """C1: a Panasonic P2 card is ONE card rooted at the folder holding
    CONTENTS/, its AUDIO essence never becomes an Unidentified card, ICON
    isn't unclassified media, and the card moves intact."""

    def setUp(self):
        super().setUp()
        self.card = os.path.join(self.job, "P2_CARD1")
        c = os.path.join(self.card, "CONTENTS")
        for clip in ("0001AB", "0002AB"):
            write(os.path.join(c, "VIDEO", clip + ".MXF"), MXF)
            write(os.path.join(c, "AUDIO", clip + "00.MXF"), MXF)
            write(os.path.join(c, "AUDIO", clip + "01.MXF"), MXF)
            write(os.path.join(c, "CLIP", clip + ".XML"),
                  b"<P2Main><ClipContent><Device><Manufacturer>Panasonic</Manufacturer>"
                  b"<Model>AJ-PX270</Model></Device></ClipContent></P2Main>")
            write(os.path.join(c, "ICON", clip + ".BMP"), b"BM" + b"\0" * 4096)
            write(os.path.join(c, "PROXY", clip + ".MP4"), movie_bytes())
            write(os.path.join(c, "PROXY", clip + ".BIN"), b"\0" * 64)
            write(os.path.join(c, "VOICE", clip + "00.WAV"), b"RIFF" + b"\0" * 4096)
        self.cards = scan_input_folder(self.job)

    def test_one_card_rooted_above_contents(self):
        self.assertEqual(len(self.cards), 1, [(c.camera_label, c.card_folder) for c in self.cards])
        card = self.cards[0]
        self.assertEqual(_real(card.card_folder), _real(self.card))
        self.assertEqual(card.card_id, "P2CARD1")
        self.assertEqual(card.camera_type, "Panasonic")
        self.assertEqual(card.camera_label, "AJ-PX270")
        self.assertEqual(sorted(c.filename for c in card.clips), ["0001AB.MXF", "0002AB.MXF"])
        self.assertFalse(any(c.camera_type == "Unknown" for c in self.cards),
                         "P2 audio essence became an Unidentified video card")

    def test_proxy_folder_skipped_as_in_camera_proxy(self):
        skipped = engine.get_scan_in_camera_proxies()
        self.assertEqual(sum(s["count"] for s in skipped), 2)
        self.assertTrue(all("P2" in s["reason"] for s in skipped))
        self.assertIn("P2", in_camera_proxy_reason(
            os.path.join(self.card, "CONTENTS", "PROXY", "0001AB.MP4")))

    def test_reorg_moves_whole_card_and_flags_nothing(self):
        plan = build_reorganize_plan(self.job, self.cards, assignments=[
            {"source": self.card, "date": "20260203"}])
        self.assertEqual(plan.blocked, [], plan.blocked)
        self.assertEqual(plan.needs_review, [])
        self.assertEqual([_real(m.source) for m in plan.moves], [_real(self.card)])
        self.assertIn(os.path.join("20260203", "Videos", "AJ-PX270", "P2_CARD1"),
                      plan.moves[0].destination)
        self.assertEqual(engine._find_unclassified_media_folders(
            self.job, [self.card]), [])

    def test_companion_dirs_recognized(self):
        contents = Path(self.card, "CONTENTS")
        for d in ("AUDIO", "CLIP", "ICON", "PROXY", "VOICE"):
            self.assertTrue(engine._is_p2_companion_dir(contents / d), d)
        self.assertFalse(engine._is_p2_companion_dir(contents / "VIDEO"))
        # Without the card detected, ICON / AUDIO still aren't unclassified on
        # their own (the VIDEO folder is the one surfaced).
        flagged = dict(engine._find_unclassified_media_folders(self.job, []))
        self.assertEqual([Path(f).name for f in flagged], ["VIDEO"])

    def test_sibling_proxy_beside_card(self):
        self.assertEqual(_real(derive_proxy_dir(self.cards[0])),
                         _real(self.card + "_Proxy"))


class AssignmentReversalTests(TempDirCase):
    """H1: withdrawing a label / date really withdraws it."""

    def test_label_withdrawn_returns_to_review(self):
        folder = os.path.join(self.job, "Mystery")
        write(os.path.join(folder, "clip.mov"), movie_bytes())
        cards = scan_input_folder(self.job)
        assigned = build_reorganize_plan(self.job, cards, assignments=[
            {"source": folder, "camera_label": "FX3", "date": "20260203"}])
        self.assertEqual(len(assigned.moves), 1)
        self.assertEqual(cards[0].camera_label, "FX3")
        plan = build_reorganize_plan(self.job, cards, assignments=None)
        self.assertEqual(plan.moves, [], "withdrawn label still moved the card")
        self.assertEqual([_real(i["source"]) for i in plan.needs_review], [_real(folder)])
        card = cards[0]
        self.assertEqual((card.camera_type, card.camera_label), ("Unknown", "Unidentified"))
        self.assertTrue(card.needs_review)
        self.assertEqual(card.review_reason, "unidentified-camera")
        self.assertIsNone(card.date_override)
        self.assertFalse(card.assignment_confirmed)

    def test_date_withdrawn_returns_to_detected_date(self):
        card = fx.make_braw_card(self.job, reel="A001")
        cards = scan_input_folder(self.job)
        before = build_reorganize_plan(self.job, cards).moves[0].date
        moved = build_reorganize_plan(self.job, cards, assignments=[
            {"source": card, "date": "20250704"}])
        self.assertEqual(moved.moves[0].date, "20250704")
        after = build_reorganize_plan(self.job, cards, assignments=[])
        self.assertEqual(after.moves[0].date, before)
        self.assertIsNone(cards[0].date_override)

    def test_confirm_withdrawn(self):
        fx.make_braw_card(self.job, reel="A001")
        cards = scan_input_folder(self.job)
        engine.apply_card_assignments(cards, [{"source": cards[0].card_folder, "confirm": True}])
        self.assertTrue(cards[0].assignment_confirmed)
        engine.apply_card_assignments(cards, None)
        self.assertFalse(cards[0].assignment_confirmed)


class ProxyAnchorTests(TempDirCase):
    """M1: proxy routing never walks above the scanned folder, unidentified
    folders get their proxies beside them, and a volume root keeps its proxy
    folder inside the volume."""

    def test_loose_clips_deep_under_media(self):
        folder = os.path.join(self.job, "Media", "ClientX", "Day1", "random")
        write(os.path.join(folder, "clip_0001.mp4"), movie_bytes())
        card = scan_input_folder(self.job)[0]
        self.assertEqual(card.camera_label, "Unidentified")
        self.assertEqual(_real(derive_proxy_dir(card)), _real(folder + "_Proxy"))
        # Still beside the folder after the user names the camera.
        engine.apply_card_assignments([card], [{"source": card.card_folder,
                                                "camera_label": "FX3"}])
        self.assertEqual(_real(derive_proxy_dir(card)), _real(folder + "_Proxy"))

    def test_walk_stops_at_scan_root(self):
        picked = os.path.join(self.root, "Videos", "ShootDay")
        card_dir = fx.make_braw_card(picked, reel="A001")
        card = scan_input_folder(picked)[0]
        # Unbounded, the walk would reach Videos/ and name ShootDay_Proxy,
        # a folder OUTSIDE what the user picked.
        self.assertEqual(_real(derive_proxy_dir(card)), _real(card_dir + "_Proxy"))
        card.scan_root = None
        self.assertEqual(_real(derive_proxy_dir(card)), _real(picked + "_Proxy"))
        self.assertEqual(_real(derive_proxy_dir(card, scan_root=picked)),
                         _real(card_dir + "_Proxy"))
        spec = engine.build_timeline_specs([card], scan_root=picked, final_dirs=True)[0]
        self.assertEqual(_real(spec.proxy_dir), _real(card_dir + "_Proxy"))

    def test_volume_root_keeps_proxy_inside(self):
        self.assertEqual(engine._proxy_base_dir("/Volumes/T7", "sibling", ""),
                         Path("/Volumes/T7/T7_Proxy"))
        self.assertEqual(engine._proxy_base_dir("/", "sibling", "", "X_Proxy"),
                         Path("/X_Proxy"))
        self.assertEqual(engine._proxy_base_dir("/Volumes/T7/A001", "sibling", ""),
                         Path("/Volumes/T7/A001_Proxy"))
        self.assertEqual(engine._proxy_base_dir("/Volumes/T7", "custom_root", "/out"),
                         Path("/out/T7_Proxy"))


class BrandFalsePositiveTests(TempDirCase):
    """M4: user text and NLE XMP never claim a camera."""

    def test_nle_xmp_mentioning_dji_source(self):
        xmp = (b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF><rdf:Description '
               b'xmpMM:DerivedFrom="DJI_0001.MP4" stRef:filePath="/Volumes/DJI/DJI_0001.MP4">'
               b'<tiff:Make>DJI</tiff:Make><tiff:Model>Mavic 3</tiff:Model>'
               b'</rdf:Description></rdf:RDF></x:xmpmeta>')
        p = write(os.path.join(self.job, "Exports", "edit_v3.mov"),
                  movie_bytes(udta=atom(b"XMP_", xmp) + qt_text(b"\xa9swr", "Premiere Pro")))
        self.assertIsNone(classify_media_file(p, {}))

    def test_user_title_ninja_promo(self):
        p = write(os.path.join(self.job, "Exports", "Ninja_Edit.mov"),
                  movie_bytes(udta=qt_text(b"\xa9nam", "Ninja Promo")))
        self.assertIsNone(classify_media_file(p, {}))

    def test_model_word_without_atomos_maker(self):
        p = write(os.path.join(self.job, "Exports", "promo.mov"),
                  movie_bytes(udta=qt_text(b"\xa9mod", "Shogun 7")))
        r = classify_media_file(p, {})
        self.assertFalse(any(e.camera_type == "Atomos" for e in (r.evidence if r else [])))

    def test_keys_title_ignored_but_make_kept(self):
        def keys_meta(pairs):
            names = b"".join(struct.pack(">I", 8 + len(k)) + b"mdta" + k for k, _ in pairs)
            keys = full(b"keys", struct.pack(">I", len(pairs)) + names)
            items = b""
            for i, (_k, v) in enumerate(pairs, 1):
                data = atom(b"data", struct.pack(">II", 1, 0) + v)
                items += struct.pack(">I", 8 + len(data)) + struct.pack(">I", i) + data
            return atom(b"meta", full(b"hdlr", b"\0" * 4 + b"mdta" + b"\0" * 12) + keys
                        + atom(b"ilst", items))
        title = write(os.path.join(self.job, "Exports", "a.mov"), movie_bytes(meta=keys_meta(
            [(b"com.apple.quicktime.title", b"DJI Mavic 3 flight")])))
        self.assertIsNone(classify_media_file(title, {}))
        make = write(os.path.join(self.job, "Drone", "b.mov"), movie_bytes(meta=keys_meta(
            [(b"com.apple.quicktime.make", b"DJI"),
             (b"com.apple.quicktime.model", b"Mavic 3 Pro")])))
        r = classify_media_file(make, {})
        self.assertEqual((r.camera_type, r.camera_label), ("DJI", "Mavic 3 Pro"))


class MediaProbeChannelBoundTests(unittest.TestCase):
    """L1: v2 (and v0) sound entries can't claim absurd channel counts."""

    def entry(self, version, ch16=0, ch32=0):
        b = bytearray(64)
        struct.pack_into(">I", b, 0, 64)
        b[4:8] = b"lpcm"
        struct.pack_into(">H", b, 16, version)
        struct.pack_into(">H", b, 24, ch16)
        struct.pack_into(">I", b, 48, ch32)
        return bytes(b)

    def test_bounds(self):
        f = media_probe._audio_entry_channels
        self.assertEqual(f(self.entry(0, ch16=2)), 2)
        self.assertEqual(f(self.entry(2, ch16=3, ch32=6)), 6)
        self.assertEqual(f(self.entry(2, ch16=3, ch32=64)), 64)
        self.assertIsNone(f(self.entry(2, ch16=3, ch32=65)))
        self.assertIsNone(f(self.entry(2, ch16=3, ch32=0xFFFFFFFF)))
        self.assertIsNone(f(self.entry(0, ch16=0)))
        self.assertIsNone(f(self.entry(1, ch16=500)))


class BridgeStateTests(TempDirCase):
    """M2 / M3 / M5 / H1 bridge state."""

    def setUp(self):
        super().setUp()
        import bridge
        self.bridge = bridge
        self._saved = dict(bridge._state)
        bridge._state.clear()
        bridge._state.update(cards_raw=[], output_path="", resolve=None)

    def tearDown(self):
        self.bridge._state.clear()
        self.bridge._state.update(self._saved)
        super().tearDown()

    def test_scan_resets_destination_and_reorg_state(self):
        fx.make_braw_card(self.job, reel="A001")
        st = self.bridge._state
        st.update(output_path="/elsewhere", source_path="/old", output_mode="custom_root",
                  output_base="/lucid", available_gb=9.0, preflight_done=True,
                  selected_sources=["/old/A"], force_rerender=True,
                  reorg_assignments=[{"source": "/old/A", "camera_label": "X"}],
                  reorg_plan=object(), reorg_folder_template="camera_first")
        self.bridge.handle_scan({"path": self.job})
        self.assertEqual(st["scan_path"], self.job)
        self.assertEqual(st["source_path"], self.job)
        self.assertEqual((st["output_path"], st["output_mode"], st["output_base"]),
                         ("", "sibling", ""))
        self.assertEqual(st["available_gb"], 0.0)
        self.assertFalse(st["preflight_done"])
        self.assertIsNone(st["selected_sources"])
        self.assertFalse(st["force_rerender"])
        self.assertIsNone(st["reorg_assignments"])
        self.assertIsNone(st["reorg_plan"])
        self.assertIsNone(st["reorg_folder_template"])
        self.assertEqual(self.bridge._source_path(st["cards_raw"]), self.job)

    def test_source_path_used_everywhere(self):
        src = Path(self.bridge.__file__).read_text()
        self.assertNotIn("source_path = str(Path(cards[0].card_folder).parent)", src)
        self.assertEqual(src.count("source_path = _source_path(cards)"), 3)

    def test_execute_with_changed_assignments_replans(self):
        folder = os.path.join(self.job, "Mystery")
        write(os.path.join(folder, "clip.mov"), movie_bytes())
        self.bridge.handle_scan({"path": self.job})
        labeled = [{"source": folder, "camera_label": "FX3", "date": "20260203"}]
        plan = self.bridge.handle_reorganize_plan({"path": self.job, "assignments": labeled})
        self.assertEqual(len(plan["moves"]), 1)
        # The user withdrew the label before executing: nothing may move.
        res = self.bridge.handle_reorganize_execute({"assignments": []}, req_id=7)
        self.assertTrue(res["replan_required"])
        self.assertFalse(res["executed"])
        self.assertEqual(res["plan"]["moves"], [])
        self.assertTrue(os.path.isdir(folder))
        self.assertEqual(self.bridge._state["reorg_assignments"], [])
        # A different label → different moves than previewed → re-review.
        relabeled = [{"source": folder, "camera_label": "FX6", "date": "20260203"}]
        res = self.bridge.handle_reorganize_execute({"assignments": relabeled}, req_id=8)
        self.assertTrue(res["replan_required"])
        self.assertIn("FX6", res["plan"]["moves"][0]["destination"])
        self.assertEqual(self.bridge._state["reorg_assignments"], relabeled)
        self.assertTrue(os.path.isdir(folder))

    def test_check_output_profile_returns_counts(self):
        cam_a = os.path.join(self.job, "CamA")
        cam_b = os.path.join(self.job, "CamB")
        data = movie_bytes(traks=[video_trak(timescale=24, delta=1, samples=240)])
        for folder in (cam_a, cam_b):
            for stem in ("clip_01", "clip_02"):
                write(os.path.join(folder, stem + ".mov"), data)
        for stem in ("clip_01", "clip_02"):
            fx.write_proxy_file(cam_a + "_Proxy", stem, duration_sec=10.0)
        self.bridge.handle_scan({"path": self.job})
        self.bridge.handle_refresh_destination({"output_mode": "sibling", "output_path": self.job})
        with mock.patch.object(self.bridge, "connect_to_resolve", return_value=None), \
                mock.patch.object(self.bridge, "setup_resolve_env"):
            res = self.bridge.handle_check_output_profile({})
            json.dumps(res)
            self.assertEqual(res["clips_to_render"], 2)
            self.assertEqual(res["clips_proxied"], 2)
            self.assertEqual([s["card_id"] for s in res["skipped_cards"]], ["CAMA"])
            self.assertEqual(len(res["cards"]), 2)
            # force_rerender (remembered from refresh) counts every clip.
            self.bridge._state["force_rerender"] = True
            res = self.bridge.handle_check_output_profile({})
            self.assertEqual(res["clips_to_render"], 4)
            self.assertEqual(res["skipped_cards"], [])

    def test_refresh_destination_applies_and_clears_assignments(self):
        folder = os.path.join(self.job, "Mystery")
        write(os.path.join(folder, "clip.mov"), movie_bytes())
        self.bridge.handle_scan({"path": self.job})
        res = self.bridge.handle_refresh_destination({
            "output_mode": "sibling",
            "output_path": self.job,
            "assignments": [{"source": folder, "camera_label": "FX6"}],
        })
        self.assertEqual(res["cards"][0]["camera_label"], "FX6")
        self.assertIn("FX6", res["camera_summary"])
        # Clearing assignments restores the original Unidentified label.
        res2 = self.bridge.handle_refresh_destination({
            "output_mode": "sibling",
            "output_path": self.job,
            "assignments": [],
        })
        self.assertEqual(res2["cards"][0]["camera_label"], "Unidentified")
        # proxy_folder is populated even before any proxies exist on disk.
        self.assertTrue(res2["cards"][0]["proxy_folder"].endswith("Mystery_Proxy"))

    def test_real_world_sony_venice2_axsm_and_fx6_firmware_and_nikon_ncth(self):
        # 1. Sony Venice 2 AXSM card: nested same-name root + Clip/<clip>/ + MPC-3628
        v2 = os.path.join(self.job, "Venice2", "A999CL77", "A999CL77")
        write(os.path.join(v2, "MEDIAPRO.xml"),
              b'<?xml version="1.0"?><MediaProfile xmlns="http://xmlns.sony.net/pro/metadata/mediaprofile">'
              b'<Properties><System systemKind=" ver.9.990"/></Properties></MediaProfile>')
        for stem in ("A999C001_220101FH", "A999C002_220101G6"):
            cdir = os.path.join(v2, "Clip", stem)
            write(os.path.join(cdir, stem + ".mxf"), b"\x00" * 64)
            write(os.path.join(cdir, stem + "M01.xml"),
                  b'<NonRealTimeMeta><Device manufacturer="Sony" modelName="MPC-3628"/></NonRealTimeMeta>')

        # 2. Sony FX6 XDROOT/Clip with firmware suffix 'ILME-FX6V ver.5.020'
        fx6 = os.path.join(self.job, "FX6", "B006", "XDROOT", "Clip")
        write(os.path.join(fx6, "B006C001_261102DP.MXF"), b"\x00" * 64)
        write(os.path.join(fx6, "B006C001_261102DPM01.XML"),
              b'<NonRealTimeMeta><Device manufacturer="Sony" modelName="ILME-FX6V ver.5.020"/></NonRealTimeMeta>')

        # 3. Nikon Z7 II MOV with NCDT containing NCTG + NCTH JPEG thumbnail containing 'DJI'
        ncth = atom(b"NCTH", b"\xff\xd8\xff\xdb random jpeg bytes !DJI! more bytes \xff\xd9")
        nctg = atom(b"NCTG", b"NIKON CORPORATION NIKON Z 7_2 Ver.01.01")
        ncdt = atom(b"NCDT", nctg + ncth)
        nikon_mov = movie_bytes(udta=ncdt)
        nikon_dir = os.path.join(self.job, "Photos", "NIKON Z 7_2", "DCIM", "118NZ7_2")
        write(os.path.join(nikon_dir, "DSC_2620.MOV"), nikon_mov)

        cards = engine.scan_input_folder(self.job)
        by_label = {c.camera_label: c for c in cards}
        self.assertEqual(set(by_label.keys()), {"Venice2", "FX6", "Z7II"})
        self.assertEqual(len(by_label["Venice2"].clips), 2)
        self.assertEqual(Path(by_label["Venice2"].card_folder).name, "A999CL77")
        self.assertEqual(Path(by_label["FX6"].card_folder).name, "B006")
        self.assertFalse(by_label["Z7II"].needs_review)


# ===========================================================================
# Phase B: clock-reset warnings, already-organized count, Nikon DCIM cards,
# Fujifilm / Insta360, engine module split
# ===========================================================================

def _venice_card(card_dir, reel="A001", yymmdd="220101"):
    """A Sony Venice 2 AXSM-style card whose clip names carry ``yymmdd``."""
    write(os.path.join(card_dir, "MEDIAPRO.xml"),
          b'<?xml version="1.0"?><MediaProfile xmlns="http://xmlns.sony.net/'
          b'pro/metadata/mediaprofile"><Properties><System systemKind=" ver.9.990"/>'
          b'</Properties></MediaProfile>')
    for n in (1, 2):
        stem = f"{reel}C00{n}_{yymmdd}1U"
        cdir = os.path.join(card_dir, "Clip", stem)
        write(os.path.join(cdir, stem + ".mxf"), b"\x00" * 64)
        write(os.path.join(cdir, stem + "M01.xml"),
              b'<NonRealTimeMeta><Device manufacturer="Sony" modelName="MPC-3628"/>'
              b'</NonRealTimeMeta>')
    return card_dir


def _nikon_mov(model=b"NIKON Z 8"):
    nctg = atom(b"NCTG", b"NIKON CORPORATION " + model + b" Ver.01.00")
    return movie_bytes(udta=atom(b"NCDT", nctg))


def _video_moves(plan):
    return [m for m in plan.moves if m.media_type == "video"]


class ClockResetWarningTests(TempDirCase):
    def _scan_plan(self, **kw):
        cards = scan_input_folder(self.job)
        return cards, build_reorganize_plan(self.job, cards, **kw)

    def test_reset_clock_inside_dated_folder_warns(self):
        card = _venice_card(os.path.join(self.job, "20261028", "A001CL77"))
        cards, plan = self._scan_plan()
        self.assertEqual(len(plan.date_warnings), 1, plan.warnings)
        w = plan.date_warnings[0]
        self.assertEqual(w["source"], card)
        self.assertEqual(w["card_id"], "A001")
        self.assertEqual(w["camera_label"], "Venice2")
        self.assertEqual((w["detected_date"], w["suggested_date"]), ("20220101", "20261028"))
        self.assertIn("2022-01-01", w["reason"])
        self.assertIn("2026-10-28", w["reason"])
        self.assertTrue(any("clock may be reset" in x for x in plan.warnings))
        # Advisory only: the clip date still routes the card until overridden.
        self.assertIn(os.sep + "20220101" + os.sep, _video_moves(plan)[0].destination)
        d = plan.to_dict()
        self.assertEqual(d["date_warnings"], plan.date_warnings)
        json.dumps(d)

    def test_date_override_clears_warning(self):
        card = _venice_card(os.path.join(self.job, "20261028", "A001CL77"))
        cards, plan = self._scan_plan(assignments=[{"source": card, "date": "20261028"}])
        self.assertEqual(plan.date_warnings, [])
        self.assertIn(os.sep + "20261028" + os.sep, _video_moves(plan)[0].destination)

    def test_small_gap_is_not_a_reset(self):
        # Shot just after midnight / a day off: normal drift, no warning.
        _venice_card(os.path.join(self.job, "20261028", "A001CL77"), yymmdd="261029")
        _cards, plan = self._scan_plan()
        self.assertEqual(plan.date_warnings, [])

    def test_no_ancestor_date_no_warning(self):
        _venice_card(os.path.join(self.job, "Venice", "A001CL77"))
        _cards, plan = self._scan_plan()
        self.assertEqual(plan.date_warnings, [])


class AlreadyOrganizedTests(TempDirCase):
    def test_reorganized_tree_counts_and_moves_nothing(self):
        fx.make_canon_crm_card(self.job, reel="A001", model="C400")
        fx.make_audio_card(self.job)
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        self.assertGreaterEqual(len(plan.moves), 2)
        self.assertEqual(plan.already_organized_count, 0)
        for m in plan.moves:
            os.makedirs(os.path.dirname(m.destination), exist_ok=True)
            os.rename(m.source, m.destination)
        root = plan.root_path
        cards2 = scan_input_folder(root)
        plan2 = build_reorganize_plan(root, cards2, job_name=plan.job_name)
        self.assertEqual(plan2.moves, [], [(m.source, m.destination) for m in plan2.moves])
        self.assertEqual(plan2.blocked, [])
        self.assertEqual(plan2.already_organized_count, 2)
        self.assertEqual(plan2.to_dict()["already_organized_count"], 2)


class NikonDcimCardTests(TempDirCase):
    def _hybrid_card(self, parent, name="Z8_A", sub="100NZ8__", clip="DSC_0001.MOV"):
        card = os.path.join(parent, name)
        dcim = os.path.join(card, "DCIM", sub)
        write(os.path.join(dcim, clip), _nikon_mov())
        write(os.path.join(dcim, "DSC_0002.NEF"), b"\0" * 2048)
        write(os.path.join(dcim, "DSC_0003.JPG"), b"\xff\xd8\xff" + b"\0" * 2048)
        write(os.path.join(card, "NIKON", "SETTINGS.BIN"), b"\0" * 64)
        return card

    def test_card_anchors_at_dcim_root_one_card_across_subfolders(self):
        card = self._hybrid_card(self.job)
        write(os.path.join(card, "DCIM", "101NZ8__", "DSC_0101.MOV"), _nikon_mov())
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 1, [(c.card_id, c.card_folder) for c in cards])
        c = cards[0]
        self.assertEqual(_real(c.card_folder), _real(card))
        self.assertEqual(c.card_id, "Z8A")
        self.assertEqual(c.camera_label, "Z8")
        self.assertFalse(c.needs_review)
        self.assertEqual(len(c.clips), 2)

    def test_hybrid_stills_and_video_move_as_one_unit(self):
        card = self._hybrid_card(os.path.join(self.job, "20261028"))
        os.makedirs(card + "_Reports")
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        self.assertEqual(plan.blocked, [], plan.warnings)
        self.assertEqual([m for m in plan.moves if m.media_type == "photo"], [])
        sources = sorted(_real(m.source) for m in plan.moves)
        self.assertEqual(sources, sorted([_real(card), _real(card + "_Reports")]))
        dest = next(m.destination for m in plan.moves if _real(m.source) == _real(card))
        self.assertIn(os.path.join("20261028", "Videos", "Z8"), dest)

    def test_multi_day_dcim_cards_route_without_offload_collision(self):
        day1 = self._hybrid_card(os.path.join(self.job, "20261027"))
        # The body's file counter keeps going, so day 2 has other clip names.
        day2 = self._hybrid_card(os.path.join(self.job, "20261028"), clip="DSC_0201.MOV")
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 2)
        self.assertEqual({c.card_id for c in cards}, {"Z8A"})
        plan = build_reorganize_plan(self.job, cards)
        self.assertEqual(plan.blocked, [], plan.warnings)
        by_src = {_real(m.source): m for m in plan.moves}
        self.assertIn(_real(day1), by_src)
        self.assertIn(_real(day2), by_src)
        self.assertEqual(by_src[_real(day1)].date, "20261027")
        self.assertEqual(by_src[_real(day2)].date, "20261028")

    def test_same_day_dcim_offloads_still_blocked(self):
        self._hybrid_card(os.path.join(self.job, "OffloadA"))
        self._hybrid_card(os.path.join(self.job, "OffloadB"))
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        self.assertEqual(_video_moves(plan), [])
        reasons = {b["reason"].split(" ")[0] for b in plan.blocked}
        self.assertIn("offload-collision", reasons)

    def test_cinema_reel_on_different_days_still_blocked(self):
        fx.make_canon_crm_card(os.path.join(self.job, "20261027"), reel="A001",
                               embed_date="261027")
        fx.make_canon_crm_card(os.path.join(self.job, "20261028"), reel="A001",
                               embed_date="261028")
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        self.assertEqual(_video_moves(plan), [])
        self.assertTrue(any(b["reason"].startswith("offload-collision") for b in plan.blocked))

    def test_dcim_style_card_ids(self):
        for cid in ("100CANON", "100MSDCF", "118NZ7_2", "100GOPRO", "100MEDIA", "DCIM"):
            card = engine.CardInfo(camera_type="X", camera_label="X", card_id=cid,
                                   card_folder="/x/" + cid)
            self.assertTrue(engine._is_dcim_style_card(card), cid)
        for cid in ("A001", "CANONA001", "B006"):
            card = engine.CardInfo(camera_type="X", camera_label="X", card_id=cid,
                                   card_folder="/x/" + cid)
            self.assertFalse(engine._is_dcim_style_card(card), cid)


class FujifilmInsta360Tests(TempDirCase):
    def test_registered(self):
        names = {type(d).__name__ for d in detectors.DETECTORS}
        self.assertTrue({"FujifilmDetector", "Insta360Detector"} <= names)
        for eco in ("Fujifilm", "Insta360"):
            self.assertIn(eco, detectors._DETECTOR_MAP)
            self.assertIn(eco, GENERIC_ECOSYSTEM_LABELS)
        self.assertIn(".insv", VIDEO_EXTENSIONS)
        import bridge
        self.assertIn("Fujifilm", bridge._GENERIC_LABEL_MAP)
        self.assertIn("Insta360", bridge._GENERIC_LABEL_MAP)

    def _fuji(self, model, name="DSCF0001.MOV"):
        udta = qt_text(b"\xa9mak", "FUJIFILM")
        if model:
            udta += qt_text(b"\xa9mod", model)
        return write(os.path.join(self.job, "Fuji", name), movie_bytes(udta=udta))

    def test_fujifilm_models(self):
        for model, label in (("X-H2S", "XH2S"), ("X-H2", "XH2"), ("GFX100 II", "GFX100II"),
                             ("GFX100S II", "GFX100SII"), ("GFX100S", "GFX100S")):
            r = classify_media_file(self._fuji(model), {})
            self.assertEqual((r.camera_type, r.camera_label, r.confidence),
                             ("Fujifilm", label, "strong"), model)

    def test_fujifilm_generic_goes_to_review(self):
        r = classify_media_file(self._fuji(None), {})
        self.assertEqual((r.camera_type, r.camera_label), ("Fujifilm", "Fujifilm"))
        self.assertTrue(scan_input_folder(self.job)[0].needs_review)

    def test_fujifilm_stands_down_on_nikon_and_apple(self):
        p = write(os.path.join(self.job, "Mixed", "DSC_0001.MOV"),
                  movie_bytes(udta=atom(b"NCDT", atom(b"NCTG", b"NIKON CORPORATION NIKON Z 8"))
                              + qt_text(b"\xa9cmt", "x") + qt_text(b"\xa9mak", "FUJIFILM")))
        r = classify_media_file(p, {})
        self.assertFalse(any(e.camera_type == "Fujifilm" for e in r.evidence))
        data = fx.make_quicktime_movie_bytes(model="iPhone 15 Pro",
                                             extra_keys=(("com.fujifilm.note", "FUJIFILM X-T5"),))
        p = write(os.path.join(self.job, "Phone", "IMG_0001.MOV"), data)
        r = classify_media_file(p, {})
        self.assertEqual(r.camera_type, "Apple")
        self.assertFalse(any(e.camera_type == "Fujifilm" for e in r.evidence))

    def test_insv_definitive_with_model(self):
        p = write(os.path.join(self.job, "X4", "VID_20261028_101500_00_001.insv"),
                  movie_bytes(udta=qt_text(b"\xa9mod", "Insta360 X4")))
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label, r.confidence),
                         ("Insta360", "Insta360 X4", "definitive"))
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 1)
        self.assertFalse(cards[0].needs_review)

    def test_insv_without_model_is_generic(self):
        p = write(os.path.join(self.job, "X4", "VID_0001.insv"), b"\0" * 9000)
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label, r.confidence),
                         ("Insta360", "Insta360", "definitive"))
        self.assertTrue(scan_input_folder(self.job)[0].needs_review)

    def test_insta360_mp4_header_and_longest_first(self):
        p = write(os.path.join(self.job, "Ace", "VID_0001.mp4"),
                  movie_bytes(udta=qt_text(b"\xa9mak", "Insta360")
                              + qt_text(b"\xa9mod", "Insta360 Ace Pro 2")))
        r = classify_media_file(p, {})
        self.assertEqual((r.camera_type, r.camera_label, r.confidence),
                         ("Insta360", "Insta360 Ace Pro 2", "strong"))
        self.assertEqual(detectors._match_model_map("Insta360 GO 3S",
                                                    detectors.Insta360Detector.MODEL_MAP),
                         "Insta360 GO 3S")


class EngineModuleSplitTests(unittest.TestCase):
    def test_models_and_backend_reexported(self):
        import models
        import resolve_backend
        for name in ("CAMERA_STRUCTURES", "VIDEO_EXTENSIONS", "SKIP_EXTENSIONS",
                     "MIN_CLIP_DURATION_SEC", "GENERIC_ECOSYSTEM_LABELS",
                     "APPLE_DEVICE_ECOSYSTEM", "P2_COMPANION_DIRS", "sanitize_label",
                     "MediaClip", "CardInfo", "TimelineSpec", "RenderResult",
                     "ReorgCancelled", "ReorgMove", "ReorgConflict", "ReorgPlan",
                     "PreflightResult", "RenderPlan"):
            self.assertIs(getattr(engine, name), getattr(models, name), name)
        for name in ("REUSE_PROJECT_NAME", "PROJECT_MODES", "STAGING_PREFIX",
                     "setup_resolve_env", "connect_to_resolve", "read_clip_properties",
                     "_current_project_name", "_reopen_project", "_format_resolve_fps",
                     "_set_setting", "_select_premiere_preset", "_staging_dir_name",
                     "_clear_staging", "_item_name", "_embedded_audio_channels",
                     "_apply_audio_mapping", "_apply_luts", "_apply_pad_scaling",
                     "_open_render_project", "_media_by_stem", "_delete_xml",
                     "render_proxies", "_post_render_cleanup", "write_render_log"):
            self.assertIs(getattr(engine, name), getattr(resolve_backend, name), name)
        # The backend reaches engine-owned helpers through the loaded engine.
        self.assertIs(resolve_backend._engine(), engine)


if __name__ == "__main__":
    unittest.main()


# ===========================================================================
# Phase C review fixes: bounded DCIM anchoring, engulf guard, path identity,
# occupied destinations, organized audio/photo climbs, DCIM offload
# allowance, scan-root-bounded dates, clock-reset re-run stability, polish
# ===========================================================================

def _canon_mp4():
    return movie_bytes(udta=atom(b"CNTH", b"Canon EOS R5"))


class BoundedDcimAnchorTests(TempDirCase):

    def _nikon_in(self, *parts, name="DSC_0001.MOV"):
        return write(os.path.join(self.job, *parts, name), _nikon_mov())

    def test_sibling_dcim_never_anchors_a_loose_clip(self):
        write(os.path.join(self.job, "Shoot", "DCIM", "100NZ8__", "DSC_0900.JPG"),
              b"\xff\xd8\xff" + b"\0" * 2048)
        clip = self._nikon_in("Shoot", "Z8_flat")
        self.assertEqual(engine._find_card_folder(clip, "Nikon", scan_root=self.job),
                         os.path.join(self.job, "Shoot", "Z8_flat"))
        self.assertEqual(engine._find_card_folder(clip, "Canon_MP4", scan_root=self.job),
                         os.path.join(self.job, "Shoot", "Z8_flat"))
        cards = scan_input_folder(self.job)
        self.assertEqual([_real(c.card_folder) for c in cards],
                         [_real(os.path.join(self.job, "Shoot", "Z8_flat"))])

    def test_card_root_with_foreign_siblings_anchors_at_dcim(self):
        clip = self._nikon_in("Day1", "DCIM", "100NZ8__")
        os.makedirs(os.path.join(self.job, "Day1", "Notes"))
        write(os.path.join(self.job, "Day1", "ARRI_A001", "x.txt"), b"x")
        want = os.path.join(self.job, "Day1", "DCIM")
        for cam in ("Nikon", "Canon_MP4"):
            self.assertEqual(engine._find_card_folder(clip, cam, scan_root=self.job), want)

    def test_card_root_with_only_companions_anchors_at_root(self):
        clip = self._nikon_in("Z8_A", "DCIM", "100NZ8__")
        for d in ("NIKON", "MISC", "PRIVATE", "Z8_A_Reports", ".Spotlight-V100"):
            os.makedirs(os.path.join(self.job, "Z8_A", d))
        write(os.path.join(self.job, "Z8_A", "offload.mhl"), b"<mhl/>")
        self.assertEqual(engine._find_card_folder(clip, "Nikon", scan_root=self.job),
                         os.path.join(self.job, "Z8_A"))
        # A media file at the card root is not a sidecar.
        write(os.path.join(self.job, "Z8_A", "stray.wav"), b"RIFF")
        self.assertEqual(engine._find_card_folder(clip, "Nikon", scan_root=self.job),
                         os.path.join(self.job, "Z8_A", "DCIM"))

    def test_never_anchors_at_or_above_scan_root(self):
        clip = self._nikon_in("DCIM", "100NZ8__")
        # The DCIM's parent IS the scan root: the card is DCIM itself.
        self.assertEqual(engine._find_card_folder(clip, "Nikon", scan_root=self.job),
                         os.path.join(self.job, "DCIM"))
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 1)
        self.assertEqual(_real(cards[0].card_folder), _real(os.path.join(self.job, "DCIM")))
        self.assertEqual(cards[0].card_id, "ADO5982PAYPAL")
        # A DCIM folder above the scan root never anchors a clip inside it.
        sub = os.path.join(self.job, "DCIM", "100NZ8__")
        self.assertEqual(engine._find_card_folder(clip, "Nikon", scan_root=sub), sub)

    def test_xfvc_reel_anchors_at_card_root(self):
        clip = write(os.path.join(self.job, "CanonA", "XFVC", "REEL_0001", "A001.MP4"),
                     _canon_mp4())
        self.assertEqual(engine._find_card_folder(clip, "Canon_MP4", scan_root=self.job),
                         os.path.join(self.job, "CanonA"))

    def test_backwards_compatible_without_scan_root(self):
        clip = self._nikon_in("Z8_A", "DCIM", "100NZ8__")
        self.assertEqual(engine._find_card_folder(clip, "Nikon"),
                         os.path.join(self.job, "Z8_A"))


class EngulfGuardTests(TempDirCase):

    def test_card_containing_another_card_is_blocked(self):
        outer = fx.make_canon_crm_card(self.job, reel="A001", model="C400")
        inner = fx.make_canon_crm_card(os.path.join(self.job, "Nested"), reel="B002",
                                       model="C400")
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 2)
        a = next(c for c in cards if c.card_id == "A001")
        # Simulate a mis-anchored card whose folder swallows the other card.
        a.card_folder = self.job
        plan = build_reorganize_plan(self.root, cards, job_name="ado_5982_paypal")
        self.assertFalse(any(_real(m.source) == _real(self.job) for m in plan.moves))
        blocked = [b for b in plan.blocked if b["reason"].startswith("contains-other-card")]
        self.assertEqual(len(blocked), 1, plan.blocked)
        self.assertEqual(_real(blocked[0]["source"]), _real(self.job))
        self.assertTrue(outer and inner)

    def test_helper(self):
        mk = lambda cid, folder: engine.CardInfo(  # noqa: E731
            camera_type="X", camera_label="X", card_id=cid, card_folder=folder)
        a, b, c = mk("A", "/v/a"), mk("B", "/v/a/b"), mk("C", "/v/c")
        found = engine._engulfing_cards([a, b, c], set())
        self.assertEqual(list(found), [id(a)])
        self.assertEqual(engine._engulfing_cards([a, b, c], {id(b)}), {})


class PathIdentityAndOccupiedTests(TempDirCase):

    def test_paths_same_through_symlink(self):
        real = os.path.join(self.root, "real")
        os.makedirs(os.path.join(real, "x"))
        link = os.path.join(self.root, "link")
        os.symlink(real, link)
        self.assertTrue(engine._paths_same(os.path.join(link, "x"), os.path.join(real, "x")))
        self.assertTrue(engine._paths_same(os.path.join(link, "nope"),
                                           os.path.join(real, "nope")))
        self.assertFalse(engine._paths_same(os.path.join(real, "x"), real))
        if os.path.isdir("/private/tmp"):
            self.assertTrue(engine._paths_same("/tmp", "/private/tmp"))

    def _organize(self, plan):
        for m in plan.moves:
            os.makedirs(os.path.dirname(m.destination), exist_ok=True)
            os.rename(m.source, m.destination)

    def test_rerun_through_symlinked_scan_path_is_already_organized(self):
        fx.make_canon_crm_card(self.job, reel="A001", model="C400")
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        self._organize(plan)
        link = os.path.join(self.root, "link_root")
        os.symlink(plan.root_path, link)
        cards2 = scan_input_folder(link)
        plan2 = build_reorganize_plan(link, cards2, job_name=plan.job_name)
        self.assertEqual(plan2.moves, [])
        self.assertEqual(plan2.blocked, [], plan2.warnings)
        self.assertEqual(plan2.already_organized_count, 1)

    def test_new_drop_onto_organized_destination_is_blocked_in_plan(self):
        organized = os.path.join(self.job, "20261028", "Audio", "833")
        write(os.path.join(organized, "833 SD1", "T001.wav"), b"RIFF" + b"\0" * 64)
        write(os.path.join(self.job, "20261028", "drop", "833 SD1", "T009.wav"),
              b"RIFF" + b"\0" * 64)
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        self.assertEqual(plan.already_organized_count, 1, plan.warnings)
        self.assertEqual([m for m in plan.moves if m.media_type == "audio"], [])
        reasons = [b["reason"] for b in plan.blocked]
        self.assertTrue(any(r.startswith("destination-occupied") for r in reasons), reasons)

    def test_organized_audio_rolls_never_climb_into_recorder_folder(self):
        organized = os.path.join(self.job, "20261028", "Audio", "833")
        for roll in ("833 SD1", "833 SD2"):
            write(os.path.join(organized, roll, "T001.wav"), b"RIFF" + b"\0" * 64)
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        self.assertEqual(plan.moves, [], [(m.source, m.destination) for m in plan.moves])
        self.assertEqual(plan.blocked, [], plan.warnings)
        self.assertEqual(plan.already_organized_count, 2)

    def test_organized_photo_dcim_never_climbs_into_camera_folder(self):
        dcim = os.path.join(self.job, "20261028", "Photos", "Canon", "DCIM")
        write(os.path.join(dcim, "100CANON", "IMG_0001.CR2"), b"II*\0" + b"\0" * 64)
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        self.assertEqual(plan.moves, [], [(m.source, m.destination) for m in plan.moves])
        self.assertEqual(plan.already_organized_count, 1, plan.warnings)


class DcimOffloadAllowanceTests(NikonDcimCardTests):

    def test_regex_needs_a_letter(self):
        rx = engine._DCIM_STYLE_CARD_ID
        for cid in ("100CANON", "118NZ7_2", "100MSDCF"):
            self.assertTrue(rx.match(cid), cid)
        for cid in ("20260305", "100000", "123_456"):
            self.assertIsNone(rx.match(cid), cid)

    def test_cinema_reel_under_dcim_is_not_dcim_style(self):
        card = engine.CardInfo(camera_type="X", camera_label="X", card_id="A001",
                               card_folder=os.path.join(self.job, "CanonA001"))
        card.clips = [engine.MediaClip(
            path=os.path.join(self.job, "CanonA001", "DCIM", "100CANON", "A001.MP4"),
            filename="A001.MP4", extension=".mp4", card_id="A001",
            camera_type="X", card_folder=card.card_folder)]
        self.assertFalse(engine._is_dcim_style_card(card))

    def test_dcim_outside_card_folder_does_not_count(self):
        card = engine.CardInfo(camera_type="X", camera_label="X", card_id="CAMX",
                               card_folder=os.path.join(self.job, "CamX"))
        card.clips = [engine.MediaClip(
            path=os.path.join(self.job, "DCIM", "CamX", "C.MP4"), filename="C.MP4",
            extension=".mp4", card_id="CAMX", camera_type="X",
            card_folder=card.card_folder)]
        self.assertFalse(engine._is_dcim_style_card(card))

    def test_mtime_only_dates_stay_blocked(self):
        a = self._hybrid_card(os.path.join(self.job, "OffloadA"))
        b = self._hybrid_card(os.path.join(self.job, "OffloadB"), clip="DSC_0201.MOV")
        for card, day in ((a, 1), (b, 5)):
            for dirpath, _d, files in os.walk(card):
                for f in files:
                    t = 1767225600 + day * 86400   # 2026-01-0x
                    os.utime(os.path.join(dirpath, f), (t, t))
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        self.assertEqual(_video_moves(plan), [])
        self.assertTrue(any(b_["reason"].startswith("offload-collision")
                            for b_ in plan.blocked))

    def test_identical_clips_on_different_dates_stay_blocked(self):
        self._hybrid_card(os.path.join(self.job, "20261027"))
        self._hybrid_card(os.path.join(self.job, "20261028"))   # same names + sizes
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        self.assertEqual(_video_moves(plan), [])
        self.assertTrue(any(b_["reason"].startswith("offload-collision")
                            for b_ in plan.blocked))


class ScanRootDateTests(TempDirCase):

    def test_ancestor_date_stops_at_scan_root(self):
        outer = os.path.join(self.root, "20250101", "shoot")
        card = os.path.join(outer, "CardX")
        os.makedirs(card)
        self.assertEqual(engine._extract_date_from_ancestors(Path(card)), "20250101")
        self.assertIsNone(engine._extract_date_from_ancestors(Path(card), scan_root=outer))
        # The scan root's own name still counts.
        dated_root = os.path.join(self.root, "20261028")
        inner = os.path.join(dated_root, "CardY")
        os.makedirs(inner)
        self.assertEqual(engine._extract_date_from_ancestors(Path(inner),
                                                             scan_root=dated_root),
                         "20261028")
        # A path outside the scan root is walked as before.
        self.assertEqual(engine._extract_date_from_ancestors(Path(card), scan_root=inner),
                         "20250101")

    def test_plan_ignores_dated_folder_above_scan(self):
        scan = os.path.join(self.root, "20250101", "ado_5982_paypal_shoot")
        _venice_card(os.path.join(scan, "A001CL77"), yymmdd="261028")
        plan = build_reorganize_plan(scan, scan_input_folder(scan))
        self.assertEqual(plan.date_warnings, [])          # no 2025 vs 2026 "reset"
        self.assertIn(os.sep + "20261028" + os.sep, _video_moves(plan)[0].destination)


class ClockResetRerunTests(TempDirCase):

    def test_card_filed_under_folder_date_is_not_moved_back(self):
        card = _venice_card(os.path.join(self.job, "20261028", "A001CL77"))
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards,
                                     assignments=[{"source": card, "date": "20261028"}])
        moves = _video_moves(plan)
        self.assertEqual(len(moves), 1)
        os.makedirs(os.path.dirname(moves[0].destination), exist_ok=True)
        os.rename(moves[0].source, moves[0].destination)
        # Re-run with no assignment: still a clock-reset card, but already in
        # its organized place under the folder date, so it stays.
        plan2 = build_reorganize_plan(plan.root_path, scan_input_folder(plan.root_path),
                                      job_name=plan.job_name)
        self.assertEqual(plan2.moves, [], [(m.source, m.destination) for m in plan2.moves])
        self.assertEqual(plan2.blocked, [], plan2.warnings)
        self.assertEqual(plan2.already_organized_count, 1)
        # Already filed under its folder date: a clean re-run says nothing.
        self.assertEqual(plan2.date_warnings, [])
        self.assertFalse(any("clock may be reset" in w for w in plan2.warnings),
                         plan2.warnings)


class PhaseCPolishTests(unittest.TestCase):

    def test_gfx100rf_model(self):
        self.assertEqual(detectors.FujifilmDetector.MODEL_MAP.get("GFX100RF"), "GFX100RF")

    def test_engine_binding_is_guarded(self):
        import inspect
        src = inspect.getsource(engine)
        self.assertIn("_mod = sys.modules.get(__name__)", src)
        import resolve_backend
        self.assertIs(resolve_backend._engine(), engine)


# ===========================================================================
# Phase E polish: re-run stability on organized trees, card-root companions
# ===========================================================================

class PhaseEAnchorTests(TempDirCase):

    def _nikon_in(self, *parts, name="DSC_0001.MOV"):
        return write(os.path.join(self.job, *parts, name), _nikon_mov())

    def test_big_firmware_bin_at_card_root_is_a_companion(self):
        clip = self._nikon_in("Z8_A", "DCIM", "100NZ8__")
        write(os.path.join(self.job, "Z8_A", "FIRMWARE.BIN"), b"\0" * (2 * 1024 * 1024))
        for d in ("System Volume Information", "LOST.DIR", "CONTENTS", "CRM"):
            os.makedirs(os.path.join(self.job, "Z8_A", d))
        self.assertEqual(engine._find_card_folder(clip, "Nikon", scan_root=self.job),
                         os.path.join(self.job, "Z8_A"))

    def test_organized_videos_camera_dcim_is_not_climbed(self):
        clip = self._nikon_in("20261028", "Videos", "Z8", "DCIM", "100NZ8__")
        want = os.path.join(self.job, "20261028", "Videos", "Z8", "DCIM")
        self.assertEqual(engine._find_card_folder(clip, "Nikon", scan_root=self.job), want)
        # camera_first-ish Videos/<camera>/<YYYYMMDD>/DCIM: not climbed either.
        clip2 = self._nikon_in("Videos", "Z8", "20261029", "DCIM", "100NZ8__")
        self.assertEqual(engine._find_card_folder(clip2, "Nikon", scan_root=self.job),
                         os.path.join(self.job, "Videos", "Z8", "20261029", "DCIM"))

    def test_organized_videos_dcim_rerun_counts_in_place(self):
        self._nikon_in("20261028", "Videos", "Z8", "DCIM", "100NZ8__")
        cards = scan_input_folder(self.job)
        self.assertEqual(len(cards), 1)
        plan = build_reorganize_plan(self.job, cards)
        self.assertEqual(plan.moves, [], [(m.source, m.destination) for m in plan.moves])
        self.assertEqual(plan.blocked, [], plan.warnings)
        self.assertEqual(plan.already_organized_count, 1)

    def test_xfvc_card_root_uses_the_same_guards(self):
        clip = write(os.path.join(self.job, "Day1", "XFVC", "REEL_0001", "A001.MP4"),
                     _canon_mp4())
        os.makedirs(os.path.join(self.job, "Day1", "Notes"))
        self.assertEqual(engine._find_card_folder(clip, "Canon_MP4", scan_root=self.job),
                         os.path.join(self.job, "Day1", "XFVC"))
        organized = write(os.path.join(self.job, "Videos", "R5", "XFVC", "REEL_0001",
                                       "A002.MP4"), _canon_mp4())
        self.assertEqual(engine._find_card_folder(organized, "Canon_MP4", scan_root=self.job),
                         os.path.join(self.job, "Videos", "R5", "XFVC"))
        # The XFVC parent IS the scan root: the card is XFVC itself.
        sub = os.path.join(self.job, "Day1")
        self.assertEqual(engine._find_card_folder(clip, "Canon_MP4", scan_root=sub),
                         os.path.join(sub, "XFVC"))


class PhaseERerunTests(TempDirCase):

    def test_organized_audio_roll_keeps_recorder_folder(self):
        roll = os.path.join(self.job, "20261028", "Audio", "833", "ROLL_A")
        for n in (1, 2):
            write(os.path.join(roll, f"T00{n}.wav"), b"RIFF" + b"\0" * 64)
        found = engine._find_audio_folders(self.job)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["recorder_model"], "833")
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        self.assertEqual(plan.moves, [], [(m.source, m.destination) for m in plan.moves])
        self.assertEqual(plan.blocked, [], plan.warnings)
        self.assertEqual(plan.already_organized_count, 1)

    def test_camera_first_photos_rerun_stays_put(self):
        dcim = os.path.join(self.job, "Photos", "Canon", "20261028", "DCIM", "100CANON")
        for n in (1, 2):
            write(os.path.join(dcim, f"IMG_000{n}.CR3"), b"\0" * 2048)
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job),
                                     folder_template="camera_first")
        self.assertEqual(plan.moves, [], [(m.source, m.destination) for m in plan.moves])
        self.assertEqual(plan.blocked, [], plan.warnings)
        self.assertEqual(plan.already_organized_count, 1)

    def test_photo_self_nested_move_is_blocked(self):
        # Scanning a pure stills folder directly: its planned destination
        # sits inside itself, which must be blocked, never moved.
        card = os.path.join(self.job, "STILLS")
        write(os.path.join(card, "IMG_0001.CR3"), b"\0" * 2048)
        plan = build_reorganize_plan(card, scan_input_folder(card), job_name="STILLS")
        self.assertEqual([m for m in plan.moves if m.media_type == "photo"], [])
        nested = [b for b in plan.blocked if b.get("media_type") == "photo"
                  and b["reason"].startswith("self-nested")]
        self.assertEqual(len(nested), 1, plan.blocked)
        self.assertEqual(_real(nested[0]["source"]), _real(card))


# ---------------------------------------------------------------------------
# Pass 1 audit fixes: proxy conflicts/ownership, Sony card ids, reorg sweep,
# log merge/undo, stranded proxy warning, job name / MHL sanitizing.
# ---------------------------------------------------------------------------

def _real_p(p):
    return os.path.realpath(str(p))


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ptx_pass1_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)


class SonyStructuralCardIdTests(_TmpCase):
    """M4: Card1/M4ROOT/CLIP/C0001.MP4 and Card2/... never both become CLIP."""

    def _sony(self, name):
        clip = os.path.join(self.root, name, "M4ROOT", "CLIP")
        os.makedirs(clip)
        with open(os.path.join(clip, "C0001.MP4"), "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42" + fx._FILLER)
        with open(os.path.join(self.root, name, "M4ROOT", "MEDIAPRO.XML"), "w") as f:
            f.write('<?xml version="1.0"?><mediaprofile xmlns="http://xmlns.sony.net/'
                    'pro/metadata/mediaprofile"><System systemKind="ILME-FX3"/>'
                    '</mediaprofile>')

    def test_card_id_from_card_folder(self):
        self._sony("Card1")
        self._sony("Card2")
        cards = scan_input_folder(self.root)
        ids = sorted(c.card_id for c in cards)
        self.assertEqual(ids, ["CARD1", "CARD2"])
        self.assertNotIn("CLIP", ids)

    def test_helper_walks_past_structural_names(self):
        from pathlib import Path as P
        self.assertEqual(engine._card_id_from_folder(P("/v/Card_7/M4ROOT"), P("/v/x/CLIP")),
                         "CARD7")
        self.assertEqual(engine._card_id_from_folder(P("/DCIM"), P("/A001")), "A001")


class CustomRootConflictTests(_TmpCase):
    """H3: a finished proxy of ANOTHER clip in a shared custom root is never
    deleted or rendered over; broken files still are."""

    def setUp(self):
        super().setUp()
        cam = os.path.join(self.root, "day2", "C400")
        fx.make_canon_cinema_card(cam, model="C400", letter="F", xfvc=2)
        self.cards = scan_input_folder(os.path.join(self.root, "day2"))
        self.card = self.cards[0]
        for c in self.card.clips:
            c.width, c.height, c.fps, c.audio_channels = 3840, 2160, 23.976, 2
            c.duration_sec = 64.0
        self.out = os.path.join(self.root, "Proxies")
        engine._assign_proxy_dirs(self.cards, "custom_root", self.out)
        self.pdir = derive_proxy_dir(self.card, "custom_root", self.out)
        s0, s1 = (Path(c.filename).stem for c in self.card.clips)
        # Day 1's finished proxy with the same name (another clip: 10 s long)
        self.foreign = fx.write_proxy_file(self.pdir, s0, duration_sec=10.0)
        # A crashed render's leftover
        self.broken = fx.write_proxy_file(self.pdir, s1, broken="no_moov")

    def test_conflict_flagged_kept_and_not_rendered(self):
        plan = prepare_render(self.cards, self.root, "custom_root", self.out)
        c0, c1 = self.card.clips
        self.assertTrue(c0.proxy_conflict)
        self.assertEqual(c0.proxy_state, "bad")
        self.assertIn("belongs to a different clip", c0.proxy_problem)
        self.assertFalse(c1.proxy_conflict)
        self.assertTrue(os.path.exists(self.foreign), "foreign proxy deleted")
        self.assertFalse(os.path.exists(self.broken), "broken proxy kept")
        rendered = [c for s in plan.specs for c in s.clips]
        self.assertEqual(rendered, [c1])
        self.assertEqual(self.card.proxy_conflict_count, 1)

    def test_preflight_warns_and_excludes(self):
        pf = engine.run_preflight_checks(self.cards, self.out, self.root, 0,
                                         output_mode="custom_root", output_base=self.out)
        self.assertEqual(pf.clips_to_render, 1)
        self.assertTrue(any("won't render" in w for w in pf.warnings), pf.warnings)

    def test_force_rerender_renders_conflict_without_deleting(self):
        plan = prepare_render(self.cards, self.root, "custom_root", self.out,
                              force_rerender=True)
        self.assertEqual(sum(len(s.clips) for s in plan.specs), 2)
        self.assertTrue(os.path.exists(self.foreign))

    def test_sibling_mode_has_no_conflicts(self):
        engine._detect_existing_proxies(self.cards, Path(self.root), "sibling", "")
        self.assertFalse(any(c.proxy_conflict for c in self.card.clips))


class FlatProxyOwnerTests(_TmpCase):
    """M3: a card's finished flat proxies stay visible when a same-named card
    arrives; only the newcomer gets a subfolder."""

    def setUp(self):
        super().setUp()
        cam = os.path.join(self.root, "20261110", "Videos", "C400")
        fx.make_canon_cinema_card(cam, model="C400", letter="F", xfvc=2,
                                  folder_name="CanonF_0001")
        fx.make_canon_cinema_card(cam, model="C400", letter="F", xfvc=2,
                                  folder_name="CanonF_0001_reshoot")
        self.cards = scan_input_folder(self.root)
        self.assertEqual(len(self.cards), 2)
        self.a = next(c for c in self.cards if c.card_folder.endswith("CanonF_0001"))
        self.b = next(c for c in self.cards if c is not self.a)
        for card, dur in ((self.a, 64.0), (self.b, 30.0)):
            for c in card.clips:
                c.fps, c.duration_sec = 23.976, dur
        self.flat = cam + "_Proxy"

    def test_no_proxies_both_get_subfolders(self):
        engine._assign_proxy_dirs(self.cards)
        self.assertIsNotNone(self.a.proxy_subfolder)
        self.assertIsNotNone(self.b.proxy_subfolder)

    def test_flat_owner_keeps_flat_folder(self):
        for c in self.a.clips:
            fx.write_proxy_file(self.flat, Path(c.filename).stem, duration_sec=64.0)
        engine._assign_proxy_dirs(self.cards)
        self.assertIsNone(self.a.proxy_subfolder)
        self.assertIsNotNone(self.b.proxy_subfolder)
        engine._detect_existing_proxies(self.cards, Path(self.root))
        self.assertEqual(self.a.proxy_status, "complete")
        self.assertEqual(self.b.proxy_status, "none")
        plan = prepare_render(self.cards, self.root)
        self.assertEqual({c.path for s in plan.specs for c in s.clips},
                         {c.path for c in self.b.clips})
        self.assertNotEqual(_real_p(plan.specs[0].proxy_dir), _real_p(self.flat))

    def test_ambiguous_claim_keeps_subfolders(self):
        for c in self.b.clips:
            c.duration_sec = 64.0
        for c in self.a.clips:
            fx.write_proxy_file(self.flat, Path(c.filename).stem, duration_sec=64.0)
        engine._assign_proxy_dirs(self.cards)
        self.assertIsNotNone(self.a.proxy_subfolder)
        self.assertIsNotNone(self.b.proxy_subfolder)


class _ReorgCase(_TmpCase):
    def setUp(self):
        super().setUp()
        self.job = os.path.join(self.root, "ado_5950_spot")
        os.makedirs(self.job)

    def _execute(self):
        cards = scan_input_folder(self.job)
        plan = build_reorganize_plan(self.job, cards)
        return plan, engine.execute_reorganize(plan)


class ReorgSweepTests(_ReorgCase):
    """H5: only folders emptied by a move are removed."""

    def test_untouched_empty_folders_survive(self):
        exports = os.path.join(self.job, "04_Exports")
        audio = os.path.join(self.job, "Audio")
        os.makedirs(exports)
        os.makedirs(audio)
        fx.make_canon_crm_card(os.path.join(self.job, "DIT_Wrapper"), reel="A001",
                               model="C400", folder_name="CanonA001")
        plan, result = self._execute()
        self.assertTrue(result["success"], result)
        self.assertTrue(os.path.isdir(exports), "user template dir swept")
        self.assertTrue(os.path.isdir(audio), "user template dir swept")
        self.assertFalse(os.path.exists(os.path.join(self.job, "DIT_Wrapper")),
                         "folder emptied by the move should go")

    def test_helper_scoped_to_moved_chains(self):
        a = Path(self.job, "w", "inner")
        a.mkdir(parents=True)
        other = Path(self.job, "other_empty")
        other.mkdir()
        removed = engine._remove_emptied_source_parents(
            [str(a / "Card")], Path(self.job), Path(self.job))
        self.assertEqual(sorted(removed), sorted([_real_p(a), _real_p(a.parent)]))
        self.assertTrue(other.is_dir())


class ReorgLogMergeUndoTests(_ReorgCase):
    """M1 + L3: a second reorganize keeps the first's moves; a clean undo
    marks the log undone so it isn't offered again."""

    def test_second_run_keeps_first_moves_and_undo_reverses_both(self):
        import bridge
        first = fx.make_canon_crm_card(self.job, reel="A001", model="C400",
                                       folder_name="CanonA001")
        plan1, r1 = self._execute()
        self.assertTrue(r1["success"], r1)
        second = fx.make_sony_m4root_card(self.job, reel="C001", model="ILME-FX3",
                                          folder_name="SonyC001")
        plan2, r2 = self._execute()
        self.assertTrue(r2["success"], r2)
        with open(r2["log_path"]) as f:
            data = json.load(f)
        done = [m for m in data["moves"] if m["status"] == "done"]
        self.assertEqual(len(done), 2, data["moves"])
        self.assertEqual(_real_p(done[0]["src"]), _real_p(first))
        self.assertEqual(_real_p(done[1]["src"]), _real_p(second))

        undo = engine.undo_reorganize(r2["log_path"])
        self.assertTrue(undo["success"], undo)
        self.assertTrue(os.path.isdir(first))
        self.assertTrue(os.path.isdir(second))
        with open(r2["log_path"]) as f:
            data = json.load(f)
        self.assertTrue(data["undone"])
        self.assertFalse([m for m in data["moves"] if m["status"] == "done"])
        self.assertEqual(bridge.handle_detect_reorg_log({"path": self.job}),
                         {"found": False})

        # A fresh reorganize after the undo starts a new log (no stale moves).
        _plan3, r3 = self._execute()
        with open(r3["log_path"]) as f:
            data = json.load(f)
        self.assertNotIn("undone", data)
        self.assertEqual(len([m for m in data["moves"] if m["status"] == "done"]), 2)


class StrandedProxyWarningTests(_ReorgCase):
    """M2: organizing a card whose sibling _Proxy folder exists warns."""

    def test_warns_about_proxy_folder_left_behind(self):
        card_dir = fx.make_canon_crm_card(os.path.join(self.job, "DIT"), reel="A001",
                                          model="C400", folder_name="CanonA001")
        cards = scan_input_folder(self.job)
        pdir = derive_proxy_dir(cards[0], "sibling", "", self.job)
        fx.write_proxy_file(pdir, Path(cards[0].clips[0].filename).stem)
        plan = build_reorganize_plan(self.job, cards)
        self.assertTrue(any(_real_p(m.source) == _real_p(card_dir) for m in plan.moves))
        self.assertTrue(any("stays where it is" in w for w in plan.warnings), plan.warnings)

    def test_no_warning_without_proxies(self):
        fx.make_canon_crm_card(os.path.join(self.job, "DIT"), reel="A001",
                               model="C400", folder_name="CanonA001")
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job))
        self.assertFalse(any("stays where it is" in w for w in plan.warnings))


class JobNameSanitizeTests(_ReorgCase):
    """M6 + L7: job names, sound-report CSV and OffShoot MHL labels."""

    def test_sanitize_job_name(self):
        self.assertEqual(engine.sanitize_job_name("../../etc"), "etc")
        self.assertEqual(engine.sanitize_job_name("Acme/Spring"), "AcmeSpring")
        self.assertEqual(engine.sanitize_job_name("  .hidden\x00 job "), "hidden job")
        for bad in ("", "..", "/", "\x00", None):
            with self.assertRaises(ValueError):
                engine.sanitize_job_name(bad)

    def test_plan_root_stays_inside_scan_folder(self):
        fx.make_canon_crm_card(self.job, reel="A001", model="C400",
                               folder_name="CanonA001")
        plan = build_reorganize_plan(self.job, scan_input_folder(self.job),
                                     job_name="../escape")
        self.assertEqual(Path(plan.root_path).parent, Path(self.job).resolve())
        self.assertEqual(plan.job_name, "escape")
        with self.assertRaises(ValueError):
            build_reorganize_plan(self.job, scan_input_folder(self.job), job_name="..")

    def test_csv_job_field_trailing_commas(self):
        drive = os.path.join(self.root, "Untitled Drive")
        sd = os.path.join(drive, "SD1")
        os.makedirs(sd)
        with open(os.path.join(sd, "REPORT.CSV"), "w") as f:
            f.write('Job,"Acme Spring",,,\nTrack,1\n')
        self.assertEqual(engine.detect_job_name(drive), "Acme Spring")
        with open(os.path.join(sd, "REPORT.CSV"), "w") as f:
            f.write("Job,Acme/Spring,,,\n")
        self.assertEqual(engine.detect_job_name(drive), "AcmeSpring")

    def test_offshoot_mhl_label_sanitized(self):
        card = Path(self.root, "card")
        card.mkdir()
        (card / "OffShoot Media Hash List - 2025-12-04 at 13.14.47 - A001 <bad>* - "
                "EMO Main.mhl").write_text("x")
        self.assertEqual(engine._extract_mhl_card_label(card), "A001_bad")


# ---------------------------------------------------------------------------
# Gemini review fixes (Pass 1 + 2)
# ---------------------------------------------------------------------------

class UndoCancelTests(_ReorgCase):
    """H1: a stopped undo reports cancelled, keeps its log path for a retry,
    leaves the log un-undone, and a retry finishes the job."""

    def _two_card_reorg(self):
        a = fx.make_canon_crm_card(self.job, reel="A001", model="C400",
                                   folder_name="CanonA001")
        b = fx.make_sony_m4root_card(self.job, reel="C001", model="ILME-FX3",
                                     folder_name="SonyC001")
        _plan, r = self._execute()
        self.assertTrue(r["success"], r)
        return a, b, r["log_path"]

    def test_cancel_mid_undo_then_retry(self):
        import threading
        a, b, log_path = self._two_card_reorg()
        stop = threading.Event()
        undo = engine.undo_reorganize(log_path, progress_callback=lambda _u: stop.set(),
                                      cancel_event=stop)
        self.assertTrue(undo["cancelled"])
        self.assertFalse(undo["success"])
        self.assertEqual(undo["moves_completed"], 1)
        self.assertEqual(undo["log_path"], log_path)
        with open(log_path) as f:
            data = json.load(f)
        self.assertNotIn("undone", data)
        self.assertEqual(len([m for m in data["moves"] if m["status"] == "done"]), 1)
        self.assertEqual(sum(os.path.isdir(p) for p in (a, b)), 1)

        retry = engine.undo_reorganize(log_path)
        self.assertTrue(retry["success"], retry)
        self.assertFalse(retry["cancelled"])
        self.assertTrue(os.path.isdir(a) and os.path.isdir(b))
        with open(log_path) as f:
            self.assertTrue(json.load(f)["undone"])

    def test_cancel_before_first_move_keeps_scaffolding(self):
        import threading
        _a, _b, log_path = self._two_card_reorg()
        with open(log_path) as f:
            dests = [m["dest"] for m in json.load(f)["moves"] if m["status"] == "done"]
        stop = threading.Event()
        stop.set()
        undo = engine.undo_reorganize(log_path, cancel_event=stop)
        self.assertTrue(undo["cancelled"])
        self.assertEqual(undo["moves_completed"], 0)
        self.assertTrue(all(os.path.isdir(d) for d in dests))

    def test_clean_undo_returns_log_path(self):
        _a, _b, log_path = self._two_card_reorg()
        undo = engine.undo_reorganize(log_path)
        self.assertTrue(undo["success"])
        self.assertEqual(undo["log_path"], log_path)

    def test_missing_log(self):
        undo = engine.undo_reorganize(os.path.join(self.root, "nope.json"))
        self.assertFalse(undo["success"])
        self.assertIsNone(undo["log_path"])


class CustomRootMixedCandidateTests(CustomRootConflictTests):
    """H3: a finished foreign proxy next to a broken file on the SAME stem is
    still a conflict (any, not all): neither is deleted nor rendered over."""

    def test_finished_plus_broken_same_stem_is_conflict(self):
        s0 = Path(self.card.clips[0].filename).stem
        extra = fx.write_proxy_file(self.pdir, s0, ext=".mp4", broken="no_moov")
        plan = prepare_render(self.cards, self.root, "custom_root", self.out)
        c0 = self.card.clips[0]
        self.assertTrue(c0.proxy_conflict)
        self.assertTrue(os.path.exists(self.foreign), "foreign proxy deleted")
        self.assertTrue(os.path.exists(extra), "conflict stem must not be cleaned")
        self.assertNotIn(c0, [c for s in plan.specs for c in s.clips])


class FlatProxyOwnerRenamingProfileTests(FlatProxyOwnerTests):
    """H4: a card's flat proxies named by a `_Proxy`-suffix profile still make
    it the flat owner when a same-named card arrives."""

    def setUp(self):
        super().setUp()
        import output_profiles as op
        self.prof = op.normalize_profile(dict(name="Sfx", format="mov", codec="H264",
                                              codec_label="H.264",
                                              filename_suffix="_Proxy"))
        for c in self.a.clips:
            fx.write_proxy_file(self.flat, Path(c.filename).stem + "_Proxy",
                                duration_sec=64.0)

    def test_renamed_flat_owner_keeps_flat_folder(self):
        engine._assign_proxy_dirs(self.cards, profile=self.prof)
        self.assertIsNone(self.a.proxy_subfolder)
        self.assertIsNotNone(self.b.proxy_subfolder)

    def test_without_profile_renamed_files_are_not_recognized(self):
        engine._assign_proxy_dirs(self.cards)
        self.assertIsNotNone(self.a.proxy_subfolder)

    def test_prepare_render_keeps_owner_flat(self):
        plan = prepare_render(self.cards, self.root, profile=self.prof)
        self.assertIsNone(self.a.proxy_subfolder)
        self.assertEqual(self.a.proxy_status, "complete")
        self.assertEqual({c.path for s in plan.specs for c in s.clips},
                         {c.path for c in self.b.clips})

    def test_preflight_keeps_owner_flat(self):
        engine.run_preflight_checks(self.cards, self.root, self.root, 0, profile=self.prof)
        self.assertIsNone(self.a.proxy_subfolder)
        self.assertEqual(self.a.proxy_status, "complete")

    # The inherited unrenamed cases don't apply with renamed flat proxies.
    def test_no_proxies_both_get_subfolders(self):
        pass

    def test_flat_owner_keeps_flat_folder(self):
        pass

    def test_ambiguous_claim_keeps_subfolders(self):
        pass
