"""
Fixture builders for synthetic camera-card directory trees.

Every builder creates a fake card tree under a caller-supplied ``root``
(always a tempfile.mkdtemp() path) and returns the path to the card folder
it created. Stub media files are tiny (a few KB at most) but contain exactly
the bytes / sidecars the matching detector in detectors.py keys on, so the
real detection code classifies them correctly without any real media.

Byte/sidecar cheat-sheet (mirrors detectors.py):
  RED         .r3d extension is definitive; "KOMODO 6K"/"V-RAPTOR" + serial
              prefix (KMDBK/KXBK + digits) in first 64 KB give the model.
  Blackmagic  .braw extension definitive; .mov needs b'blackmagic-design'
              marker in first/last 128 KB; model keyword anywhere in scan.
  Canon CRM   .crm extension definitive; b'Canon EOS <model>\\x00' header.
  Canon MXF   /CONTENTS/CLIPS path OR /CLIPSnn/ flattened OR _CANON in name;
              optional <ModelName> XML sidecar or INDEX.MIF.
  Sony        /M4ROOT/CLIP/ or /XDROOT/Clip/ path marker; MEDIAPRO.XML with
              systemKind; or per-clip {stem}M01.XML NRT sidecar with
              <Device manufacturer="Sony" modelName="ILME-FX3"/>.
  ARRI        .ari extension definitive; .mxf/.mov needs cinema clip name
              (A001C001...) + an .ale sidecar (or ALEXA/AMIRA header bytes).
  Photo       PHOTO_EXTENSIONS (.cr2/.arw/.dng...) in a /DCIM/ structure.
  Audio       AUDIO_EXTENSIONS (.wav/.mp3...); recorder model from folder
              name (833/Nomad/etc.) or SDINFO.JSON.
  Apple       .mov/.mp4 whose QuickTime moov/meta keys carry
              com.apple.quicktime.make=Apple + model=iPhone.../iPad...
"""

import os
import struct

# A small but non-trivial chunk of filler so header/tail scans have something
# to read past the markers without the files being suspiciously empty.
_FILLER = b"\x00" * 4096


# ---------------------------------------------------------------------------
# low-level helpers
# ---------------------------------------------------------------------------

def _mkdir(path):
    os.makedirs(path, exist_ok=True)
    return path


def _write_bytes(path, data):
    _mkdir(os.path.dirname(path))
    with open(path, "wb") as f:
        f.write(data)
    return path


def _write_text(path, text):
    _mkdir(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def drop_stray_ale(folder, name="shoot.ale", camera_model=None):
    """Drop a stray/project-wide ALE file into ``folder``.

    If ``camera_model`` is None the ALE has NO Camera_model column (a
    tools-exported summary). Otherwise it carries one Data row with that model.
    Used for the ARRI over-claim scenarios (#2, #4, #44).
    """
    if camera_model is None:
        text = (
            "Heading\nFIELD_DELIM\tTABS\n\n"
            "Column\nName\tStart\tEnd\n\n"
            "Data\nclip01\t01:00:00:00\t01:00:10:00\n"
        )
    else:
        text = (
            "Heading\nFIELD_DELIM\tTABS\n\n"
            "Column\nName\tCamera_model\n\n"
            "Data\nclip01\t%s\n" % camera_model
        )
    return _write_text(os.path.join(folder, name), text)


def drop_stray_wav(folder, name="tone.wav"):
    """Drop a stray scratch .wav (the audio-walk-up over-claim, #11/#41)."""
    return _write_bytes(os.path.join(folder, name), b"RIFF" + _FILLER)


# ---------------------------------------------------------------------------
# RED
# ---------------------------------------------------------------------------

def make_red_card(root, reel="A001", model_text=b"KOMODO 6K",
                  serial=b"KMDBK022540", folder_name=None):
    """RED mag: {reel}.RDM/{reel}_C001.RDC/{reel}_C001_0101AB_001.R3D

    The .R3D header carries the marketing model string and a serial prefix,
    matching REDDetector._read_model_from_header (first 64 KB scan).
    """
    card = _mkdir(os.path.join(root, folder_name or f"{reel}.RDM"))
    rdc = _mkdir(os.path.join(card, f"{reel}_C001.RDC"))
    head = b"RED2" + model_text + b"\x00" + serial + b"\x00" + _FILLER
    _write_bytes(os.path.join(rdc, f"{reel}_C001_0101AB_001.R3D"), head)
    return card


def make_red_komodox_card(root, reel="A001"):
    """Komodo-X card: header has BOTH 'KOMODO 6K' text and 'KXBK' serial.

    Encodes finding #16/#37: keyword scan yields 'Komodo 6K' but the serial
    says Komodo-X; the two different bodies should not be merged.
    """
    return make_red_card(root, reel=reel,
                         model_text=b"KOMODO 6K", serial=b"KXBK1009894")


# ---------------------------------------------------------------------------
# Blackmagic
# ---------------------------------------------------------------------------

def make_braw_card(root, reel="A001", model=b"URSA Cine 12K LF",
                   folder_name=None):
    """Blackmagic BRAW card. .braw extension is definitive. Model keyword is
    placed in the tail (BRAW stores the moov atom at end of file)."""
    card = _mkdir(os.path.join(root, folder_name or reel))
    # head marker + filler + tail model keyword
    data = b"\x00\x00\x00\x18ftypbraw" + _FILLER + model + b"\x00" + _FILLER
    _write_bytes(os.path.join(card, f"{reel}_0001.braw"), data)
    return card


def make_blackmagic_mov_card(root, reel="A001C001", model=b"BMPCC 6K Pro",
                             folder_name=None):
    """Blackmagic .mov card. Needs b'blackmagic-design' marker in head/tail."""
    card = _mkdir(os.path.join(root, folder_name or "BMD_card"))
    data = (b"\x00\x00\x00\x18ftypqt  blackmagic-design"
            + model + b"\x00" + _FILLER)
    _write_bytes(os.path.join(card, f"{reel}.mov"), data)
    return card


def make_braw_card_utf16_model(root, reel="A001",
                               model="URSA Cine 12K LF", folder_name=None):
    """BRAW whose model name is UTF-16 only (finding #57): the ASCII
    containment check in the detector misses it."""
    card = _mkdir(os.path.join(root, folder_name or reel))
    data = (b"\x00\x00\x00\x18ftypbraw" + _FILLER
            + model.encode("utf-16-be") + b"\x00" + _FILLER)
    _write_bytes(os.path.join(card, f"{reel}_0001.braw"), data)
    return card


# ---------------------------------------------------------------------------
# ARRI
# ---------------------------------------------------------------------------

def make_ari_card(root, reel="A001", model="ALEXA 35", folder_name=None):
    """ARRIRAW card. .ari extension is definitive; ALE sidecar gives model."""
    card = _mkdir(os.path.join(root, folder_name or reel))
    sub = _mkdir(os.path.join(card, f"{reel}C001"))
    _write_bytes(os.path.join(sub, f"{reel}C001_240612_R1XY.ari"),
                 b"ARRI" + _FILLER)
    if model:
        _write_ale(card, [("clip01", model)])
    return card


def make_arri_ale_card(root, reel="A001", model="ALEXA Mini LF",
                       folder_name=None, ale_in_parent=False):
    """ARRI ProRes/MXF card WITH an ALE sidecar (definitive ARRI signal).

    Layout: {reel}/{reel}C001/A001C001_240612_R1XY.mxf  + an .ale file.
    """
    card = _mkdir(os.path.join(root, folder_name or reel))
    sub = _mkdir(os.path.join(card, f"{reel}C001"))
    _write_bytes(os.path.join(sub, f"{reel}C001_240612_R1XY.mxf"),
                 b"\x06\x0e\x2b\x34" + _FILLER)  # MXF run-in
    ale_dir = card if ale_in_parent else sub
    _write_ale(ale_dir, [("clip01", model)])
    return card


def make_arri_prores_noale_card(root, reel="A001", folder_name=None):
    """ARRI Alexa ProRes .mov shoot with the ALE STRIPPED (finding #3).

    Cinema clip naming, not _CANON, no ALE, no model header. Current code
    returns [] -> the clips are silently dropped from scan/reorg. Phase 1
    must add a .mov-without-ALE header fallback so this is never dropped.
    """
    card = _mkdir(os.path.join(root, folder_name or reel))
    sub = _mkdir(os.path.join(card, f"{reel}C001"))
    # .mov with no blackmagic marker, no ALEXA header string, cinema name
    _write_bytes(os.path.join(sub, f"{reel}C001_240612_R1XY.mov"),
                 b"\x00\x00\x00\x18ftypqt  " + _FILLER)
    return card


def make_arri_mxf_header_card(root, reel="A001", model="ALEXA Mini LF",
                              folder_name=None):
    """ARRI .mxf with cinema naming and NO ALE, but model string in header.
    A genuine ARRI file carries an ARRI maker anchor ('ARRI MXF') alongside the
    model, so the header is a TRUSTWORTHY positive ARRI signal -> strong."""
    card = _mkdir(os.path.join(root, folder_name or reel))
    sub = _mkdir(os.path.join(card, f"{reel}C001"))
    data = (b"\x06\x0e\x2b\x34" + _FILLER + b"ARRI MXF\x00"
            + model.encode("ascii") + b"\x00" + _FILLER)
    _write_bytes(os.path.join(sub, f"{reel}C001_240612_R1XY.mxf"), data)
    return card


def make_arri_prores_mov_header_card(root, reel="A001", model="ALEXA",
                                     folder_name=None):
    """ARRI ProRes .mov, cinema-named, NO ALE (contract c). A genuine ARRI
    QuickTime file carries the ARRI maker atom ('com.arri') alongside the model,
    so the header is a TRUSTWORTHY positive ARRI signal -> strong, no ALE
    required."""
    card = _mkdir(os.path.join(root, folder_name or reel))
    sub = _mkdir(os.path.join(card, f"{reel}C001"))
    data = (b"\x00\x00\x00\x18ftypqt  " + _FILLER + b"com.arri\x00"
            + model.encode("ascii") + b"\x00" + _FILLER)
    _write_bytes(os.path.join(sub, f"{reel}C001_240612_R1XY.mov"), data)
    return card


def make_fake_alexa_token_card(root, reel="A001", folder_name=None):
    """A NON-ARRI cinema-named .mxf whose header contains a bare 'ALEXA' byte
    run with NO ARRI maker anchor and NO look/grade context words (HOLE 1, the
    strict case). Must NOT be claimed as a confident (strong) ARRI: it has no
    way to be told apart from a genuine ARRI file other than the missing maker
    bytes, so it must be downgraded to inferred and routed to review."""
    card = _mkdir(os.path.join(root, folder_name or reel))
    sub = _mkdir(os.path.join(card, f"{reel}C001"))
    # 'ALEXA' present, but no 'ARRI'/'com.arri'/'ARRIRAW' maker bytes anywhere.
    data = b"\x00\x00\x00\x18ftypmp42" + _FILLER + b"ALEXA\x00" + _FILLER
    _write_bytes(os.path.join(sub, f"{reel}C001_240612_R1XY.mxf"), data)
    return card


def make_mixed_ale_card(root, reel="A001", models=("ALEXA 35", "AMIRA"),
                        folder_name=None):
    """A-cam + B-cam .mxf clips sharing one combined ALE (finding #4).

    The ALE lists rows for two different camera models. Current code reads
    the first Data row and caches it for every clip in the directory, so the
    Amira clips get mislabeled 'Alexa 35'.
    """
    card = _mkdir(os.path.join(root, folder_name or reel))
    for i, _m in enumerate(models, start=1):
        _write_bytes(os.path.join(card, f"{reel}C00{i}_240612_R1XY.mxf"),
                     b"\x06\x0e\x2b\x34" + _FILLER)
    rows = [(f"{reel}C00{i}", m) for i, m in enumerate(models, start=1)]
    _write_ale(card, rows)
    return card


def _write_ale(folder, rows, name="combined.ale"):
    """Write a minimal Avid ALE with a Camera_model column.

    ``rows`` is a list of (clip_name, camera_model) tuples.
    """
    lines = [
        "Heading", "FIELD_DELIM\tTABS", "VIDEO_FORMAT\t1080", "",
        "Column", "Name\tCamera_model", "",
        "Data",
    ]
    for clip_name, model in rows:
        lines.append(f"{clip_name}\t{model}")
    return _write_text(os.path.join(folder, name), "\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Canon
# ---------------------------------------------------------------------------

def make_canon_crm_card(root, reel="A001", model="C400", folder_name=None,
                        embed_date="260203"):
    """Canon Cinema RAW Light card. .crm extension definitive; CRM header
    carries b'Canon EOS <model>'. Clip name embeds YYMMDD for date tests."""
    card = _mkdir(os.path.join(root, folder_name or f"Canon{reel}"))
    contents = _mkdir(os.path.join(card, "CONTENTS"))
    clips = _mkdir(os.path.join(contents, "CLIPS001"))
    header = b"RAW\x00Canon EOS " + model.encode("ascii") + b"\x00" + _FILLER
    _write_bytes(
        os.path.join(clips, f"{reel}C001_{embed_date}N5_CANON.CRM"), header)
    return card


def make_canon_crm_multiclip_card(root, reel="A001", model="C400",
                                  folder_name=None, clips=None):
    """Canon CRM card with MULTIPLE clips for shoot-date inference tests.

    ``clips`` is a list of (clip_suffix, embed_date_or_None) tuples, e.g.::

        [("C001", "260203"), ("C002", "260203"), ("C003", "000101")]

    Each clip is named ``{reel}{clip_suffix}_{embed_date}N5_CANON.CRM`` when an
    embed_date is given (matching _CLIP_DATE_PATTERN), or
    ``{reel}{clip_suffix}_CANON.CRM`` (NO embeddable date) when embed_date is
    None. All clips share the same card_id (``reel``) so they group into one
    card. Returns (card_path, [clip_file_paths]) so callers can os.utime the
    individual files for mtime-fallback tests.
    """
    if clips is None:
        clips = [("C001", "260203")]
    card = _mkdir(os.path.join(root, folder_name or f"Canon{reel}"))
    contents = _mkdir(os.path.join(card, "CONTENTS"))
    clipdir = _mkdir(os.path.join(contents, "CLIPS001"))
    header = b"RAW\x00Canon EOS " + model.encode("ascii") + b"\x00" + _FILLER
    paths = []
    for suffix, embed_date in clips:
        if embed_date is None:
            name = f"{reel}{suffix}_CANON.CRM"
        else:
            name = f"{reel}{suffix}_{embed_date}N5_CANON.CRM"
        p = _write_bytes(os.path.join(clipdir, name), header)
        paths.append(p)
    return card, paths


def make_canon_crm_card_long_header(root, reel="A001", folder_name=None):
    """Canon CRM whose header model string runs on without a NUL terminator
    (finding #6): 'EOS C400 SN12345 FW1.0.3.1 PROFILE-XYZ...'. The current
    regex captures the whole printable run and uses it verbatim as a folder
    name (200-char garbage path / inconsistent labels)."""
    card = _mkdir(os.path.join(root, folder_name or f"Canon{reel}"))
    contents = _mkdir(os.path.join(card, "CONTENTS"))
    clips = _mkdir(os.path.join(contents, "CLIPS001"))
    runon = b"Canon EOS C400 SN1234567 FW1.0.3.1 PROFILE-CUSTOM-LOG3-WIDE " * 4
    header = b"RAW\x00" + runon + b"\x00" + _FILLER
    _write_bytes(
        os.path.join(clips, f"{reel}C001_260203N5_CANON.CRM"), header)
    return card


def make_canon_mxf_card(root, reel="A001", model="C300 Mark III",
                        folder_name=None, with_xml=True):
    """Proper Canon MXF card under /CONTENTS/CLIPS001/ (definitive path).

    Optional per-clip XML sidecar with <ModelName>EOS C300 Mark III</ModelName>.
    """
    card = _mkdir(os.path.join(root, folder_name or f"Canon{reel}"))
    contents = _mkdir(os.path.join(card, "CONTENTS"))
    clips = _mkdir(os.path.join(contents, "CLIPS001"))
    mxf = os.path.join(clips, f"{reel}C001_260203_CANON.MXF")
    _write_bytes(mxf, b"\x06\x0e\x2b\x34" + _FILLER)
    if with_xml:
        xml = (
            '<?xml version="1.0"?>\n'
            '<NonRealTimeMeta xmlns="http://www.canon.com/ns/VideoClip">\n'
            f'  <Device><ModelName>EOS {model}</ModelName></Device>\n'
            '</NonRealTimeMeta>\n'
        )
        _write_text(os.path.join(clips, f"{reel}C001_260203_CANON.XML"), xml)
    return card


def make_stripped_canon_mxf_card(root, reel="A003", folder_name=None,
                                 embed_date="240612"):
    """Flattened Canon MXF, NO Canon header bytes (finding #8 / #22).

    A DIT re-wrapped a Canon card: removed CONTENTS/CLIPS, dropped the _CANON
    suffix, no XML/MIF/ALE, and the header has no 'Canon EOS' marker. Cinema
    A003C012 names remain. The only positive signal anywhere is ARRI's
    inferred cinema-naming guess. Safe behavior: NOT a confident ARRI claim →
    needs_review (gated, no executable move).
    """
    card = _mkdir(os.path.join(root, folder_name or f"A_{reel}"))
    # bare cinema-named .mxf, no _CANON, no CONTENTS, no sidecar, no header model
    _write_bytes(os.path.join(card, f"{reel}C012_{embed_date}.mxf"),
                 b"\x06\x0e\x2b\x34" + _FILLER)
    return card


def make_stripped_canon_mxf_card_with_header(root, reel="A003",
                                             model="C400", folder_name=None,
                                             embed_date="240612"):
    """Flattened Canon MXF WITH 'Canon EOS <model>' bytes in the MXF header
    (finding #8).

    Same stripped layout as make_stripped_canon_mxf_card (no /CONTENTS/CLIPS,
    no _CANON, no XML), but the header partition carries the Canon product
    string. The MXF-header probe must classify this as Canon (Canon_MXF /
    <model>, strong) and beat ARRI's weak cinema-naming guess.
    """
    card = _mkdir(os.path.join(root, folder_name or f"A_{reel}"))
    model_str = model if model.upper().startswith("EOS ") else f"EOS {model}"
    header = (b"\x06\x0e\x2b\x34" + _FILLER
              + b"Canon " + model_str.encode("ascii") + b"\x00" + _FILLER)
    _write_bytes(os.path.join(card, f"{reel}C012_{embed_date}.mxf"), header)
    return card


def make_canon_mp4_dcim_card(root, reel="A001", folder_name=None):
    """Canon .mp4 in a /DCIM/ structure (Canon_MP4 ecosystem)."""
    card = _mkdir(os.path.join(root, folder_name or "EOS_DIGITAL"))
    dcim = _mkdir(os.path.join(card, "DCIM", "100CANON"))
    _write_bytes(os.path.join(dcim, "MVI_0001.mp4"),
                 b"\x00\x00\x00\x18ftypmp42" + _FILLER)
    return card


def make_canon_xfvc_card(root, folder_name=None, with_photos=False,
                         flattened=False, n_clips=2):
    """EOS R5 Mark II hybrid card: XF-AVC video reels under XFVC/ with
    per-clip .CPF sidecars; stills (CR3/JPG) under DCIM/. Video never lives
    in DCIM on these bodies. ``flattened=True`` strips the XFVC/ wrapper
    (DIT offload) so detection rides on the _CANON clip name + CPF sidecar.
    """
    card = _mkdir(os.path.join(root, folder_name or "EOS_DIGITAL"))
    reel_dir = (_mkdir(os.path.join(card, "REEL_0001")) if flattened
                else _mkdir(os.path.join(card, "XFVC", "REEL_0001")))
    head = (b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 240
            + b"Canon EOS R5m2\x00" + _FILLER)
    for i in range(1, n_clips + 1):
        stem = f"A_0001C{i:03d}H260810_08243{i}EJ_CANON"
        _write_bytes(os.path.join(reel_dir, stem + ".MP4"), head)
        _write_bytes(os.path.join(reel_dir, stem + ".CPF"), b"\x00" * 64)
    if with_photos:
        dcim = _mkdir(os.path.join(card, "DCIM", "100EOSR5"))
        _write_bytes(os.path.join(dcim, "R52_0001.CR3"), _FILLER)
        _write_bytes(os.path.join(dcim, "R52_0002.JPG"), _FILLER)
    return card


# ---------------------------------------------------------------------------
# Canon current cinema bodies (C400 / C80 / C50) — real-card layouts
# ---------------------------------------------------------------------------
#
# Mirrors cards recorded in-camera (checked against real C400 + C50 offloads,
# 2025-10 .. 2026-11). One card root holds every format the body can write:
#
#   CanonD_0001/
#     CONTENTS/CLIPS001/   XF-AVC .MXF + .XML (NewsML, no ModelName) + .CPF
#                          + INDEX.MIF ("EOS C400" padded with spaces)
#     CRM/REEL_0001/       Cinema RAW Light .CRM
#     CRM/CANONMSC/M10001.CTG
#     XFVC/REEL_0001/      XF-AVC S / XF-HEVC S .MP4 + .XML + .CPF
#     XFVC/CANONMSC/M10001.CTG
#     DCIM/CANONMSC/  MISC/
#
# Clip names: {L}_{reel4}C{clip3}{fmt}{YYMMDD}_{HHMMSS}{2}_CANON, where fmt is
# A (XF-AVC MXF), X (Cinema RAW Light), H (XF-AVC S / XF-HEVC S MP4).

_CANON_UUID = (b"\x85\xc0\xb6\x87\x82\x0f\x11\xe0"
               b"\x81\x11\xf4\xce\x46\x2b\x6a\x48")


def canon_crm_header(model, model_offset=412):
    """First bytes of a real Cinema RAW Light clip: ftyp 'crx ', moov, Canon
    uuid, CNCV firmware box, then the CMT1 TIFF box whose Model string
    ('Canon EOS C400') starts at byte 412 on a real C400 clip.
    ``model_offset`` moves it (e.g. past 512) to test the read window."""
    head = (b"\x00\x00\x00\x18ftypcrx \x00\x00\x00\x01crx isom"
            b"\x00\x01\x45\x40moov\x00\x00\x46\xd0uuid" + _CANON_UUID
            + b"\x00\x00\x00\x26CNCVCanonCRM0001/02.10.00/00.00.00"
            + b"CMT1II*\x00")
    make = b"Canon\x00"
    pad = model_offset - len(head) - len(make)
    assert pad >= 0, "model_offset too small for the CRM preamble"
    return (head + b"\x00" * pad + make
            + b"Canon EOS " + model.encode("ascii") + b"\x00"
            + b"2026:11:10 06:06:24\x00" + _FILLER)


def canon_xfvc_mp4_header(model):
    """First bytes of a real XFVC .MP4 (XF-AVC S / XF-HEVC S): ftyp 'XFVC',
    moov, Canon uuid, then 'Canon\\0Canon EOS <model>' (~byte 260)."""
    return (b"\x00\x00\x00\x1cftypXFVC\x00\x00\x00\x01XFVCmp42iso2"
            b"\x00\x1f\xff\xe4moov\x00\x01\x01\x12uuid" + _CANON_UUID
            + b"\x00" * 196 + b"Canon\x00Canon EOS " + model.encode("ascii")
            + b"\x00" + _FILLER)


def _canon_newsml_xml():
    """Real C400/C50 per-clip XML is NewsML-G2 with NO ModelName element."""
    return ('<?xml version="1.0"?><newsMessage '
            'xmlns="http://iptc.org/std/nar/2006-10-01/"><header><sent>'
            '2026-11-10T06:06:24Z</sent></header><itemSet><packageItem>'
            '<itemMeta><itemClass qcode="ninat:video"></itemClass>'
            '<profile>DPP_metadata_news_af</profile></itemMeta>'
            '</packageItem></itemSet></newsMessage>')


def make_canon_cinema_card(root, model="C400", letter="D", reel=1,
                           folder_name=None, crm=0, xfvc=0, mxf=0,
                           date="261110", with_mif=True,
                           crm_model_offset=412):
    """A current Canon cinema card (C400 / C80 / C50) in its real in-camera
    layout, with ``crm`` Cinema RAW Light clips, ``xfvc`` XF-AVC S/XF-HEVC S
    MP4 clips and ``mxf`` XF-AVC MXF clips. Clip numbers run on across
    formats like they do in-camera. The MXF carries 'Canon EOS <model>' in
    its header; INDEX.MIF carries it too unless ``with_mif=False``.
    Returns the card folder path."""
    reel4 = f"{reel:04d}"
    card = _mkdir(os.path.join(root, folder_name or f"Canon{letter}_{reel4}"))
    for sub in ("MISC", os.path.join("DCIM", "CANONMSC"),
                os.path.join("CONTENTS", "CLIPS001")):
        _mkdir(os.path.join(card, sub))
    n = 0

    def stem(fmt):
        return f"{letter}_{reel4}C{n:03d}{fmt}{date}_0606{n:02d}WE_CANON"

    if crm:
        _write_bytes(os.path.join(card, "CRM", "CANONMSC", "M10001.CTG"),
                     b"\x00" * 64)
        for _ in range(crm):
            n += 1
            _write_bytes(os.path.join(card, "CRM", f"REEL_{reel4}",
                                      stem("X") + ".CRM"),
                         canon_crm_header(model, crm_model_offset))
    if xfvc:
        _write_bytes(os.path.join(card, "XFVC", "CANONMSC", "M10001.CTG"),
                     b"\x00" * 64)
        for _ in range(xfvc):
            n += 1
            base = os.path.join(card, "XFVC", f"REEL_{reel4}", stem("H"))
            _write_bytes(base + ".MP4", canon_xfvc_mp4_header(model))
            _write_text(base + ".XML", _canon_newsml_xml())
            _write_bytes(base + ".CPF", b"\x00" * 64)
    if mxf:
        clips = os.path.join(card, "CONTENTS", "CLIPS001")
        for _ in range(mxf):
            n += 1
            base = os.path.join(clips, stem("A"))
            _write_bytes(base + ".MXF",
                         b"\x06\x0e\x2b\x34" + _FILLER + b"Canon EOS "
                         + model.encode("ascii") + b"\x00" + _FILLER)
            _write_text(base + ".XML", _canon_newsml_xml())
            _write_bytes(base + ".CPF", b"\x00" * 64)
        if with_mif:
            _write_bytes(os.path.join(clips, "INDEX.MIF"),
                         b"\x00" * 64 + b"EOS " + model.encode("ascii")
                         + b" " * 12 + b"\x00" + b"\x00" * 256)
    return card


def make_canon_in_camera_proxies(card, model="C400", dest=None,
                                 only_stems=None):
    """In-camera proxies for every clip on a Canon cinema ``card``, as the
    body writes them to its proxy SD card: ``<clip>_Proxy.MP4`` (+ .XML/.CPF),
    carrying the same 'Canon EOS <model>' header as the original.

    ``dest`` defaults to a FLATTENED sibling ``{card}_InCamProxy`` — the real
    DIT offload layout on the MAX job (2026-11-10). ``only_stems`` limits
    which clips get a proxy. Returns the folder holding the proxies."""
    dest = dest or card.rstrip(os.sep) + "_InCamProxy"
    _mkdir(dest)
    for root, _dirs, files in os.walk(card):
        for f in sorted(files):
            stem, ext = os.path.splitext(f)
            if ext.upper() not in (".MP4", ".CRM", ".MXF"):
                continue
            if only_stems is not None and stem not in only_stems:
                continue
            base = os.path.join(dest, stem + "_Proxy")
            _write_bytes(base + ".MP4", canon_xfvc_mp4_header(model))
            _write_text(base + ".XML", _canon_newsml_xml())
            _write_bytes(base + ".CPF", b"\x00" * 64)
    return dest


# ---------------------------------------------------------------------------
# Sony
# ---------------------------------------------------------------------------


def add_sony_sub_proxies(card):
    """Sony XAVC in-camera proxies: ``M4ROOT/SUB/<clip>S03.MP4`` for every
    ``M4ROOT/CLIP`` original. Returns the SUB folder."""
    clip_dir = os.path.join(card, "M4ROOT", "CLIP")
    sub = _mkdir(os.path.join(card, "M4ROOT", "SUB"))
    for f in sorted(os.listdir(clip_dir)):
        stem, ext = os.path.splitext(f)
        if ext.upper() == ".MP4":
            _write_bytes(os.path.join(sub, f"{stem}S03.MP4"),
                         b"\x00\x00\x00\x18ftypmp42" + _FILLER)
    return sub

def make_sony_m4root_card(root, reel="C001", model="ILME-FX3",
                          folder_name=None, with_mediapro=True):
    """Sony card with /M4ROOT/CLIP/ path marker (definitive Sony).

    Optional MEDIAPRO.XML at the M4ROOT root with systemKind=<model>.
    """
    card = _mkdir(os.path.join(root, folder_name or "Untitled"))
    m4root = _mkdir(os.path.join(card, "M4ROOT"))
    clip = _mkdir(os.path.join(m4root, "CLIP"))
    _write_bytes(os.path.join(clip, f"{reel}C001_260203PU.MP4"),
                 b"\x00\x00\x00\x18ftypmp42" + _FILLER)
    if with_mediapro:
        xml = (
            '<?xml version="1.0"?>\n'
            '<mediaprofile xmlns="http://xmlns.sony.net/pro/metadata/mediaprofile">\n'
            f'  <System systemKind="{model}"/>\n'
            '</mediaprofile>\n'
        )
        _write_text(os.path.join(m4root, "MEDIAPRO.XML"), xml)
    return card


def make_sony_clipxml_card(root, reel="C001", model="ILME-FX30",
                           folder_name=None):
    """Sony card with M4ROOT STRIPPED, only the per-clip NRT XML sidecar
    ({stem}M01.XML) identifying the body (finding fallback path)."""
    card = _mkdir(os.path.join(root, folder_name or "CLIP"))
    stem = f"{reel}C001_260203PU"
    _write_bytes(os.path.join(card, stem + ".MP4"),
                 b"\x00\x00\x00\x18ftypmp42" + _FILLER)
    xml = (
        '<?xml version="1.0"?>\n'
        '<NonRealTimeMeta xmlns="urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.20">\n'
        f'  <Device manufacturer="Sony" modelName="{model}"/>\n'
        '</NonRealTimeMeta>\n'
    )
    _write_text(os.path.join(card, stem + "M01.XML"), xml)
    return card


def make_sony_unmodeled_card(root, reel="C001", folder_name=None):
    """Sony card whose model is unresolvable (no MEDIAPRO, no NRT XML, header
    scan fails) -> generic 'Sony' label (findings #15/#31/#61). Safe behavior:
    needs_review rather than dumping into a shared Videos/Sony/ folder."""
    card = _mkdir(os.path.join(root, folder_name or "Untitled"))
    m4root = _mkdir(os.path.join(card, "M4ROOT"))
    clip = _mkdir(os.path.join(m4root, "CLIP"))
    # no model bytes in header, no sidecars
    _write_bytes(os.path.join(clip, f"{reel}C001_260203PU.MP4"),
                 b"\x00\x00\x00\x18ftypmp42" + _FILLER)
    return card


def make_stripped_sony_mediapro_card(root, reel="C001", model="ILME-FX6",
                                     folder_name=None, ext=".mxf",
                                     mediapro_in_ancestor=False):
    """A STRIPPED Sony layout (finding #57): a video clip plus a Sony
    MEDIAPRO.XML, but NO /M4ROOT/ or /XDROOT/ path marker.

    A DIT re-organized an XDROOT/M4ROOT offload, removing the path markers but
    leaving MEDIAPRO.XML beside (or a near-ancestor of) the clip. Without #57
    such a clip surfaces NO Sony evidence and is silently dropped from the scan.

    Layout (``mediapro_in_ancestor=False`` — default):
        {folder_name}/{reel}C001_260203PU{ext}
        {folder_name}/MEDIAPRO.XML            (Sony <mediaprofile>, systemKind)

    Layout (``mediapro_in_ancestor=True`` — markers stripped, clips nested):
        {folder_name}/MEDIAPRO.XML
        {folder_name}/clips/{reel}C001_260203PU{ext}

    ``model`` is the systemKind written into MEDIAPRO.XML (an ILME-/PXW-/MPC-…
    key the detector maps to a friendly label). Pass ``model=None`` to write a
    Sony <mediaprofile> with NO systemKind — the clip must still be claimed Sony,
    but only as the inferred ecosystem (no resolvable model).

    Returns the card folder path (``{folder_name}``).
    """
    card = _mkdir(os.path.join(root, folder_name or f"{reel}_offload"))
    clip_dir = _mkdir(os.path.join(card, "clips")) if mediapro_in_ancestor else card
    header = (b"\x06\x0e\x2b\x34" + _FILLER if ext == ".mxf"
              else b"\x00\x00\x00\x18ftypmp42" + _FILLER)
    _write_bytes(os.path.join(clip_dir, f"{reel}C001_260203PU{ext}"), header)

    if model is None:
        # Genuine Sony media profile, but no body/systemKind to resolve.
        xml = (
            '<?xml version="1.0"?>\n'
            '<mediaprofile xmlns="http://xmlns.sony.net/pro/metadata/mediaprofile">\n'
            '  <Contents/>\n'
            '</mediaprofile>\n'
        )
    else:
        xml = (
            '<?xml version="1.0"?>\n'
            '<mediaprofile xmlns="http://xmlns.sony.net/pro/metadata/mediaprofile">\n'
            f'  <System systemKind="{model}"/>\n'
            '</mediaprofile>\n'
        )
    _write_text(os.path.join(card, "MEDIAPRO.XML"), xml)
    return card


def make_clip_with_foreign_mediapro(root, reel="A001", folder_name=None,
                                    ext=".mxf"):
    """A NON-Sony clip sitting next to a file literally NAMED ``MEDIAPRO.XML``
    that is NOT a Sony media profile (finding #57 hijack guard).

    The XML has a non-Sony root and no <System systemKind=...> element, so the
    stripped-Sony fallback must NOT claim the clip as Sony. Cinema-named .mxf so
    ARRI may emit an inferred guess; the contract here is purely: NOT Sony.

    Returns the card folder path.
    """
    card = _mkdir(os.path.join(root, folder_name or reel))
    header = (b"\x06\x0e\x2b\x34" + _FILLER if ext == ".mxf"
              else b"\x00\x00\x00\x18ftypmp42" + _FILLER)
    _write_bytes(os.path.join(card, f"{reel}C001_240612_R1XY{ext}"), header)
    # Same FILENAME as a Sony media profile, but unrelated content.
    xml = (
        '<?xml version="1.0"?>\n'
        '<playlist xmlns="http://example.com/arbitrary">\n'
        '  <item ref="something.mp4"/>\n'
        '</playlist>\n'
    )
    _write_text(os.path.join(card, "MEDIAPRO.XML"), xml)
    return card


def make_mxf_with_foreign_m01_xml(root, reel="A001", folder_name=None):
    """An .mxf with a coincidental {stem}M01.XML that is NOT a Sony NRT XML
    (finding #28 hijack guard).

    The XML is arbitrary (wrong root element / non-Sony manufacturer), so the
    Sony clip-XML fallback must NOT claim this clip. Cinema-named, no ALE, no
    header model — Sony emits no evidence; ARRI emits only inferred. The
    contract is purely: camera_type is NOT 'Sony'.
    """
    card = _mkdir(os.path.join(root, folder_name or reel))
    stem = f"{reel}C001_240612_R1XY"
    _write_bytes(os.path.join(card, stem + ".mxf"),
                 b"\x06\x0e\x2b\x34" + _FILLER)
    # Looks superficially like a sidecar but is not a Sony NonRealTimeMeta doc.
    xml = (
        '<?xml version="1.0"?>\n'
        '<ClipMetadata xmlns="http://example.com/arbitrary">\n'
        '  <Device manufacturer="ARRI" modelName="ALEXA 35"/>\n'
        '</ClipMetadata>\n'
    )
    _write_text(os.path.join(card, stem + "M01.XML"), xml)
    return card


def make_sony_clipxml_only(root, reel="C001", model="ILME-FX30",
                           folder_name=None):
    """A single .mp4 whose {stem}M01.XML is a genuine Sony NRT XML (contract j,
    positive half). Resolves to its model via the clip-XML fallback."""
    card = _mkdir(os.path.join(root, folder_name or "CLIP"))
    stem = f"{reel}C001_260203PU"
    _write_bytes(os.path.join(card, stem + ".MP4"),
                 b"\x00\x00\x00\x18ftypmp42" + _FILLER)
    xml = (
        '<?xml version="1.0"?>\n'
        '<NonRealTimeMeta xmlns="urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.20">\n'
        f'  <Device manufacturer="Sony" modelName="{model}"/>\n'
        '</NonRealTimeMeta>\n'
    )
    _write_text(os.path.join(card, stem + "M01.XML"), xml)
    return card


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

def make_audio_card(root, recorder="833", roll="Sound Roll 001",
                    date_folder=None, with_sdinfo=False):
    """Audio recorder card. Recorder model is taken from the folder name
    (e.g. '833') or SDINFO.JSON. Layout: [date_folder/]{recorder} SD1/...wav
    """
    base = root
    if date_folder:
        base = _mkdir(os.path.join(root, date_folder))
    roll_dir = _mkdir(os.path.join(base, roll))
    card = _mkdir(os.path.join(roll_dir, f"{recorder} SD1"))
    _write_bytes(os.path.join(card, "MixPre_001.wav"), b"RIFF" + _FILLER)
    _write_bytes(os.path.join(card, "MixPre_002.wav"), b"RIFF" + _FILLER)
    if with_sdinfo:
        _write_text(os.path.join(card, "SDINFO.JSON"), "{}")
    return roll_dir


def make_mp3_companion_card(root, date_folder="2026_02_03", name=None):
    """MP3-only backup SD card from a recorder's 2nd slot (findings #13/#42).

    No recorder clue in the path; only .mp3 files. Current code matches it to
    a known recorder on the same DATE only, which misroutes when two recorders
    share a day.
    """
    base = _mkdir(os.path.join(root, date_folder))
    card = _mkdir(os.path.join(base, name or "MP3_BACKUP"))
    _write_bytes(os.path.join(card, "001.mp3"), b"ID3" + _FILLER)
    _write_bytes(os.path.join(card, "002.mp3"), b"ID3" + _FILLER)
    return card


# ---------------------------------------------------------------------------
# Photo
# ---------------------------------------------------------------------------

def make_photo_card(root, folder_name="B001", ext=".cr2",
                    extra_subdirs=()):
    """Stills card with /DCIM/ structure (PhotoDetector -> 'Photo').

    ``extra_subdirs`` adds sibling non-photo folders (e.g. 'notes',
    'clientdeliverables') to exercise the photo-walk-up over-claim (#12).
    """
    card = _mkdir(os.path.join(root, folder_name))
    dcim = _mkdir(os.path.join(card, "DCIM", "100CANON"))
    _write_bytes(os.path.join(dcim, "IMG_0001" + ext), b"\xff\xd8\xff" + _FILLER)
    _write_bytes(os.path.join(dcim, "IMG_0002" + ext), b"\xff\xd8\xff" + _FILLER)
    for sub in extra_subdirs:
        sd = _mkdir(os.path.join(card, sub))
        _write_text(os.path.join(sd, "readme.txt"), "non-photo content")
    return card


def make_cinemadng_sequence(root, folder_name="RollX", count=4):
    """CinemaDNG motion sequence with NO DCIM (finding #14).

    A drone/BMPCC capture stored as RollX/*.dng. PhotoDetector only claims
    .dng inside /DCIM/, so these are NOT photos -> they should stay in the
    video pipeline, but the reorg photo-finder may still grab the folder.
    """
    card = _mkdir(os.path.join(root, folder_name))
    for i in range(1, count + 1):
        _write_bytes(os.path.join(card, f"clip_{i:06d}.dng"),
                     b"II*\x00" + _FILLER)
    return card


# ---------------------------------------------------------------------------
# Reorg-safety adversarial builders (greedy audio/photo walk-up over-claim)
# ---------------------------------------------------------------------------

def make_unknown_video_card(root, folder_name="A001",
                            clip_name="A001C001.xyz"):
    """A reel-named folder holding ONLY an UNCLASSIFIED video-like file.

    Writes ``{root}/{folder_name}/{clip_name}`` where ``clip_name`` carries an
    extension no detector recognizes (default ``.xyz``). It is also NOT an audio
    or photo extension, so it must never be swept into Audio/ or Photos/ by the
    reorg walk-ups (findings #11 / #15). Returns the card folder path.
    """
    card = _mkdir(os.path.join(root, folder_name))
    _write_bytes(os.path.join(card, clip_name), b"\x00" + _FILLER)
    return card


def make_reel_with_unknown_video_and_stray_wav(root, folder_name="A001",
                                               clip_name="A001C001.xyz",
                                               wav_name="scratch.wav"):
    """A reel-named folder ("A001") that holds an UNDETECTED video clip PLUS a
    stray scratch .wav (findings #11 / #15).

    Layout: ``{root}/{folder_name}/{clip_name}`` (unknown video, e.g. ``.xyz``)
    and ``{root}/{folder_name}/{wav_name}`` (a stray RIFF .wav). The danger:
    the audio walk-up sees the .wav, claims the whole reel folder, and drags the
    irreplaceable (un-proxyable) video into Audio/. The reel folder must NOT be
    an executable audio move source. Returns the reel folder path.
    """
    card = _mkdir(os.path.join(root, folder_name))
    _write_bytes(os.path.join(card, clip_name), b"\x00" + _FILLER)
    drop_stray_wav(card, name=wav_name)
    return card


def make_photo_card_with_nonphoto_siblings(root, folder_name="B001",
                                           ext=".cr2",
                                           siblings=("notes", "deliverables")):
    """A stills card whose photos live in ``{folder_name}/DCIM/100CANON/`` but
    which ALSO has sibling subfolders of NON-photo files (findings #12 / #41).

    Layout::

        {folder_name}/DCIM/100CANON/IMG_0001{ext}, IMG_0002{ext}
        {folder_name}/notes/notes.txt
        {folder_name}/deliverables/final_cut.mov   (a non-photo file)

    The danger: the photo walk-up resolves the card root to the ``{folder_name}``
    grandparent and moves the WHOLE tree into Photos/, engulfing notes/ and
    deliverables/ (which contains a video). The executable photo move source must
    be the DCIM-bearing subtree, never the ``{folder_name}`` grandparent.

    Returns (card_path, dcim_subtree_path) — ``dcim_subtree_path`` is the
    ``{folder_name}/DCIM`` folder (the legitimately-photo-bearing root).
    """
    card = _mkdir(os.path.join(root, folder_name))
    dcim = _mkdir(os.path.join(card, "DCIM", "100CANON"))
    _write_bytes(os.path.join(dcim, "IMG_0001" + ext), b"\xff\xd8\xff" + _FILLER)
    _write_bytes(os.path.join(dcim, "IMG_0002" + ext), b"\xff\xd8\xff" + _FILLER)
    notes_dir = _mkdir(os.path.join(card, siblings[0]))
    _write_text(os.path.join(notes_dir, "notes.txt"), "shoot notes — not media")
    if len(siblings) > 1:
        deliv = _mkdir(os.path.join(card, siblings[1]))
        # A real deliverable VIDEO — must never end up under Photos/.
        _write_bytes(os.path.join(deliv, "final_cut.mov"),
                     b"\x00\x00\x00\x18ftypqt  " + _FILLER)
    return card, os.path.join(card, "DCIM")


def make_audio_card_with_proxy_sibling(root, folder_name="A001",
                                       wav_name="scratch.wav",
                                       proxy_dir="footage_Proxy",
                                       proxy_clip="A001C001_proxy.mov"):
    """An audio card_root (reel folder) holding a stray scratch .wav PLUS a
    sibling ``*_Proxy/`` folder that contains a real video clip (HOLE 1).

    Layout::

        {folder_name}/{wav_name}                       (stray RIFF .wav)
        {folder_name}/{proxy_dir}/{proxy_clip}         (a real .mov — the app's
                                                        own prior proxy output)

    The ``*_Proxy`` subdir is the kind the audio walk-up's purity check used to
    PRUNE (mirroring the scan's ``*_Proxy`` skip), so the reel folder looked
    "pure audio" and was adopted — a wholesale os.rename of it would have swept
    the hidden video into Audio/. The fix descends into ``*_Proxy`` dirs, so the
    reel folder must be REFUSED (blocked), never an executable Audio/ move
    source. Returns the reel (card_root) folder path.
    """
    card = _mkdir(os.path.join(root, folder_name))
    drop_stray_wav(card, name=wav_name)
    pdir = _mkdir(os.path.join(card, proxy_dir))
    # A real QuickTime video stashed in the proxy sibling.
    _write_bytes(os.path.join(pdir, proxy_clip),
                 b"\x00\x00\x00\x18ftypqt  " + _FILLER)
    return card


def make_photo_card_with_hidden_video(root, folder_name="B001", ext=".cr2",
                                      hidden_dir=".scratch",
                                      hidden_clip="MOV_001.mov"):
    """A stills card whose photos live in ``{folder_name}/DCIM/100CANON/`` PLUS a
    HIDDEN (dot) sibling subdir holding a real video clip (HOLE 1).

    Layout::

        {folder_name}/DCIM/100CANON/IMG_0001{ext}, IMG_0002{ext}
        {folder_name}/{hidden_dir}/{hidden_clip}   (e.g. .scratch/MOV_001.mov)

    The hidden ``.scratch`` dir is the kind the climb decision used to ignore, so
    the photo walk-up would climb from DCIM up to the ``{folder_name}``
    grandparent and os.rename the WHOLE tree — sweeping the hidden video into
    Photos/. The fix makes the climb EXHAUSTIVE about siblings: ANY non-DCIM,
    non-.DS_Store sibling (including a hidden dir) blocks the climb, so the move
    stays scoped to the DCIM subtree and the grandparent is never a move source.

    Returns (card_path, dcim_subtree_path) — ``dcim_subtree_path`` is the
    ``{folder_name}/DCIM`` folder (the legitimately photo-bearing root).
    """
    card = _mkdir(os.path.join(root, folder_name))
    dcim = _mkdir(os.path.join(card, "DCIM", "100CANON"))
    _write_bytes(os.path.join(dcim, "IMG_0001" + ext), b"\xff\xd8\xff" + _FILLER)
    _write_bytes(os.path.join(dcim, "IMG_0002" + ext), b"\xff\xd8\xff" + _FILLER)
    hdir = _mkdir(os.path.join(card, hidden_dir))
    # A real QuickTime video hidden in the dot-dir.
    _write_bytes(os.path.join(hdir, hidden_clip),
                 b"\x00\x00\x00\x18ftypqt  " + _FILLER)
    return card, os.path.join(card, "DCIM")


def make_unknown_media_only_folder(root, folder_name="MysteryCard",
                                   clip_name="clip001.xyz"):
    """A folder containing ONLY an unknown video-like extension (finding #15).

    No detector claims ``.xyz``, and it is neither an audio nor a photo
    extension. The folder must never become an executable Audio/ or Photos/
    move source (it must be left/surfaced, never swept). Returns folder path.
    """
    card = _mkdir(os.path.join(root, folder_name))
    _write_bytes(os.path.join(card, clip_name), b"\x00" + _FILLER)
    return card


def make_audio_card_no_recorder_token(root, roll="Sound Roll 005",
                                      card_name="Card 1", date_folder=None,
                                      ancestor=None):
    """An audio card whose OWN folder names carry NO recorder token (#10).

    Layout: ``{root}/[ancestor/][date_folder/]{roll}/{card_name}/*.wav``. The
    ``ancestor`` (e.g. "ado-833-paypal") and/or a job folder may contain a
    recorder-like token ("833"), but the card's own ``{roll}``/``{card_name}``
    folders do NOT. A correct recorder detector must take the token from the
    card's OWN name only — never from an unrelated ancestor — so the resulting
    Audio/{recorder}/ segment must be Unknown_Recorder (or a token from the
    card's own name), NEVER "833" leaked from the ancestor.

    Returns the card folder path (the ``{card_name}`` leaf, where the .wav live).
    """
    base = root
    if ancestor:
        base = _mkdir(os.path.join(base, ancestor))
    if date_folder:
        base = _mkdir(os.path.join(base, date_folder))
    roll_dir = _mkdir(os.path.join(base, roll))
    card = _mkdir(os.path.join(roll_dir, card_name))
    _write_bytes(os.path.join(card, "rec_001.wav"), b"RIFF" + _FILLER)
    _write_bytes(os.path.join(card, "rec_002.wav"), b"RIFF" + _FILLER)
    return card


def make_mp3_companion_matching(root, date_folder="2026_02_03",
                                name="MP3_BACKUP",
                                stems=("MixPre_001", "MixPre_002")):
    """An all-MP3 companion folder whose MP3 STEMS match a given recorder's WAV
    stems (findings #13 / #42).

    Writes ``{root}/{date_folder}/{name}/{stem}.mp3`` for each stem. Pair with a
    recorder card whose WAVs share those stems so a correct attributor can match
    by stem (not just by date) and route the MP3 folder to the RIGHT recorder.
    Returns the companion folder path.
    """
    base = _mkdir(os.path.join(root, date_folder))
    card = _mkdir(os.path.join(base, name))
    for stem in stems:
        _write_bytes(os.path.join(card, stem + ".mp3"), b"ID3" + _FILLER)
    return card


def make_audio_card_custom_stems(root, recorder="833", roll="Sound Roll 001",
                                 date_folder=None,
                                 stems=("MixPre_001", "MixPre_002")):
    """Like make_audio_card but with caller-chosen WAV stems.

    Layout: ``{root}/[date_folder/]{roll}/{recorder} SD1/{stem}.wav``. Lets the
    MP3-companion stem-match test (E) build a recorder card whose WAV stems line
    up with a companion MP3 folder. Returns the roll folder path.
    """
    base = root
    if date_folder:
        base = _mkdir(os.path.join(root, date_folder))
    roll_dir = _mkdir(os.path.join(base, roll))
    card = _mkdir(os.path.join(roll_dir, f"{recorder} SD1"))
    for stem in stems:
        _write_bytes(os.path.join(card, stem + ".wav"), b"RIFF" + _FILLER)
    return roll_dir


# ---------------------------------------------------------------------------
# Phase 4 — proxy-folder scoping + scan robustness
# ---------------------------------------------------------------------------

def make_sony_offload(root, reel="A001", model="ILME-FX6",
                      folder_name="A001_day1", clip_suffixes=("C001",)):
    """One Sony offload under {root}/{folder_name}/M4ROOT/CLIP/*.MP4.

    Sony classifies on the ``/M4ROOT/CLIP/`` path marker, so two of these placed
    under a shared camera-type folder (e.g. ``Videos/FX6``) with the SAME reel
    are two DISTINCT offloads that previously collapsed to ONE camera-type
    ``_Proxy`` folder (findings #24 #46 #49). MEDIAPRO.XML gives the model so the
    label (and thus the camera-type folder name) is the same for both offloads.

    ``clip_suffixes`` controls how many clips the offload has (each
    ``{reel}{suffix}_260203PU.MP4``). Returns the offload folder path (the dir
    that contains M4ROOT).
    """
    card = _mkdir(os.path.join(root, folder_name))
    m4root = _mkdir(os.path.join(card, "M4ROOT"))
    clip = _mkdir(os.path.join(m4root, "CLIP"))
    for suffix in clip_suffixes:
        _write_bytes(os.path.join(clip, f"{reel}{suffix}_260203PU.MP4"),
                     b"\x00\x00\x00\x18ftypmp42" + _FILLER)
    xml = (
        '<?xml version="1.0"?>\n'
        '<mediaprofile xmlns="http://xmlns.sony.net/pro/metadata/mediaprofile">\n'
        f'  <System systemKind="{model}"/>\n'
        '</mediaprofile>\n'
    )
    _write_text(os.path.join(m4root, "MEDIAPRO.XML"), xml)
    return card


def make_loose_red_card(root, reel="A001", folder_name="A001",
                        model_text=b"KOMODO 6K", serial=b"KMDBK022540"):
    """A RED offload WITHOUT a .RDM/.RDC wrapper (finding #77).

    Layout: ``{root}/{folder_name}/{reel}_C001_0101AB_001.R3D`` — a single
    first-segment .R3D dropped directly in a plain folder (the DIT stripped the
    mag/clip wrappers). Scan strips the ``_NNN`` segment suffix from the display
    name, but on a loose offload Resolve names the proxy after the on-disk
    first-segment stem (``..._001.mov``). The proxy detector must accept that
    stem so a good RED proxy is recognized as complete, not needlessly partial.

    Returns the offload folder path (the dir holding the .R3D).
    """
    card = _mkdir(os.path.join(root, folder_name))
    head = b"RED2" + model_text + b"\x00" + serial + b"\x00" + _FILLER
    _write_bytes(os.path.join(card, f"{reel}_C001_0101AB_001.R3D"), head)
    return card


def _qt_atom(kind, body):
    return struct.pack(">I", 8 + len(body)) + kind + body


def _qt_sound_trak(duration_sec, channels, timescale=48000):
    """A sound trak: mdhd + hdlr 'soun' + minf/stbl/stsd with one QuickTime
    v0 sound sample description ('lpcm'-style) carrying ``channels``."""
    dur = int(round(duration_sec * timescale))
    mdhd = _qt_atom(b"mdhd", b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, timescale, dur) + b"\x00\x00\x00\x00")
    hdlr = _qt_atom(b"hdlr", b"\x00\x00\x00\x00" + b"mhlr" + b"soun" + b"\x00" * 12)
    entry_body = (b"\x00" * 6 + struct.pack(">H", 1)          # reserved, data ref index
                  + struct.pack(">HH", 0, 0) + b"\x00" * 4     # version 0, revision, vendor
                  + struct.pack(">HH", channels, 16)            # channels, sample size
                  + struct.pack(">HH", 0, 0)                    # compression id, packet size
                  + struct.pack(">I", timescale << 16))         # sample rate 16.16
    entry = struct.pack(">I", 8 + len(entry_body)) + b"lpcm" + entry_body
    stsd = _qt_atom(b"stsd", b"\x00\x00\x00\x00" + struct.pack(">I", 1) + entry)
    minf = _qt_atom(b"minf", _qt_atom(b"stbl", stsd))
    return _qt_atom(b"trak", _qt_atom(b"mdia", mdhd + hdlr + minf))


def _qt_proxy_header(duration_sec, audio_channels=0, fps=None, stts_entries=None,
                     stts_timescale=None, raster=None, video_fourcc=b"apco"):
    """ftyp + a moov with one video track whose mdhd says duration_sec, plus
    one sound track of ``audio_channels`` channels when that's > 0. ``fps``
    adds a minf/stbl/stts sample table at that frame rate (None, the
    default, writes no sample table, as before)."""
    timescale = 24000
    delta = None
    if fps:
        fps = float(fps)
        if abs(fps - round(fps)) > 0.001:          # NTSC: n*1000/1001
            timescale, delta = int(round(fps * 1.001)) * 1000, 1001
        else:
            timescale, delta = int(round(fps)) * 100, 100
    if stts_timescale:
        timescale = stts_timescale
    dur = int(round(duration_sec * timescale))
    mvhd = _qt_atom(b"mvhd", b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, timescale, dur) + b"\x00" * 80)
    mdhd = _qt_atom(b"mdhd", b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, timescale, dur) + b"\x00\x00\x00\x00")
    hdlr = _qt_atom(b"hdlr", b"\x00\x00\x00\x00" + b"mhlr" + b"vide" + b"\x00" * 12)
    table = b""
    if stts_entries:
        # Explicit [(sample_count, delta), ...] against `timescale`.
        body = struct.pack(">I", len(stts_entries)) + b"".join(
            struct.pack(">II", n, d) for n, d in stts_entries)
        stts = _qt_atom(b"stts", b"\x00\x00\x00\x00" + body)
        table = stts
    elif delta:
        frames = max(1, int(round(dur / delta)))
        stts = _qt_atom(b"stts", b"\x00\x00\x00\x00" + struct.pack(">III", 1, frames, delta))
        table = stts
    if raster:
        entry = _qt_atom(video_fourcc, b"\x00" * 24 + struct.pack(">HH", *raster) + b"\x00" * 50)
        table += _qt_atom(b"stsd", struct.pack(">II", 0, 1) + entry)
    minf = _qt_atom(b"minf", _qt_atom(b"stbl", table)) if table else b""
    trak = _qt_atom(b"trak", _qt_atom(b"mdia", mdhd + hdlr + minf))
    if audio_channels and audio_channels > 0:
        trak += _qt_sound_trak(duration_sec, audio_channels)
    return _qt_atom(b"ftyp", b"qt  \x00\x00\x02\x00qt  ") + _qt_atom(b"moov", mvhd + trak)


_MXF_PP = bytes.fromhex("060e2b34020501010d01020101")
_MXF_RIP = bytes.fromhex("060e2b34020501010d01020101110100")


def _mxf_partition(kind):
    body = b"\x00" * 88
    return _MXF_PP + bytes([kind, 0x04, 0x00]) + b"\x83" + len(body).to_bytes(3, "big") + body


def write_proxy_file(proxy_dir, stem, size_bytes=9 * 1024, ext=".mov",
                     duration_sec=10.0, broken=None, audio_channels=0, fps=None,
                     stts_entries=None, stts_timescale=None, raster=None,
                     video_fourcc=b"apco"):
    """Write a fake proxy ``{proxy_dir}/{stem}{ext}`` of about ``size_bytes``.

    It is a minimal FINISHED container, so proxy verification accepts it:
    .mov/.mp4 get ftyp + moov (one video track lasting ``duration_sec``) +
    mdat padding; .mxf gets header partition + padding + footer partition +
    Random Index Pack. ``size_bytes`` of 0 writes a zero-byte file, and a size
    below the engine's _MIN_PROXY_BYTES (8 KB) still fails the size gate
    (finding #48).

    ``broken`` simulates a render that didn't finish:
      "no_moov"   — QuickTime media data but no moov index (crashed render)
      "truncated" — the mdat says it's longer than the file (cut-off copy)
      "no_footer" — MXF without footer partition / RIP
    ``audio_channels`` > 0 adds one sound track with that many channels to a
    .mov/.mp4 (0, the default, writes video only, as before). ``fps`` gives
    the .mov/.mp4 video track a sample table at that frame rate;
    ``stts_entries`` ([(count, delta), ...], timescale 24000 unless ``fps``
    set it) writes that exact time-to-sample table instead; ``stts_timescale``
    overrides the track timescale (600 / 1000 NTSC tables).
    Creates ``proxy_dir`` if needed. Returns the proxy file path.
    """
    _mkdir(proxy_dir)
    path = os.path.join(proxy_dir, stem + ext)
    if not size_bytes:
        open(path, "wb").close()
        return path
    if ext.lower() == ".mxf":
        header = _mxf_partition(0x02)
        footer = _mxf_partition(0x04)
        rip_entries = struct.pack(">IQ", 0, 0)
        pad = max(0, size_bytes - len(header) - len(footer) - 64)
        footer_offset = len(header) + pad
        rip_entries += struct.pack(">IQ", 0, footer_offset)
        rip_body = rip_entries + struct.pack(">I", 16 + 1 + len(rip_entries) + 4)
        rip = _MXF_RIP + bytes([len(rip_entries) + 4]) + rip_body
        data = header + b"\x00" * pad
        if broken != "no_footer":
            data += footer + rip
    else:
        header = b"" if broken == "no_moov" else _qt_proxy_header(duration_sec, audio_channels, fps,
                                                                       stts_entries,
                                                                       stts_timescale, raster,
                                                                       video_fourcc)
        if broken == "no_moov":
            header = _qt_atom(b"ftyp", b"qt  \x00\x00\x02\x00qt  ")
        mdat_len = max(8, size_bytes - len(header))
        declared = mdat_len + (4096 if broken == "truncated" else 0)
        data = header + struct.pack(">I", declared) + b"mdat" + b"\x00" * (mdat_len - 8)
    with open(path, "wb") as f:
        f.write(data)
    return path


# ---------------------------------------------------------------------------
# Phase 5C — long-tail detection regressions
# ---------------------------------------------------------------------------

def make_canon_mxf_header_card(root, header_model="EOS R5 C", reel="A001",
                               folder_name=None):
    """A Canon MXF whose product string is written into the MXF header with a
    CALLER-CHOSEN spelling (finding #27).

    Lets a test write the exact body bytes ("EOS R5  C" double-space,
    "EOS R5-C" hyphen, plain "EOS R5") so the model-resolution path
    (longest-first MODEL_MAP + separator normalization) can be checked. Mirrors
    make_stripped_canon_mxf_card_with_header's header layout: an MXF run-in,
    then ``Canon <header_model>`` in the header partition. The clip lives under
    /CONTENTS/CLIPS001/ so the path-structure marker classifies it Canon_MXF.

    ``header_model`` is used verbatim after a leading "Canon " — pass e.g.
    "EOS R5  C". Returns the card folder path.
    """
    card = _mkdir(os.path.join(root, folder_name or f"Canon{reel}"))
    contents = _mkdir(os.path.join(card, "CONTENTS"))
    clips = _mkdir(os.path.join(contents, "CLIPS001"))
    header = (b"\x06\x0e\x2b\x34" + _FILLER
              + b"Canon " + header_model.encode("ascii") + b"\x00" + _FILLER)
    _write_bytes(os.path.join(clips, f"{reel}C001_260203_CANON.MXF"), header)
    return card


def make_blackmagic_mov_seam_card(root, reel="A001C001",
                                  model=b"URSA Mini Pro", folder_name=None,
                                  prefix_in_head=10):
    """A Blackmagic .mov whose b'blackmagic-design' marker STRADDLES the 128 KB
    head/tail seam (finding #52).

    The detector reads the first 128 KB (head) and, when warranted, an
    overlapping tail. A marker split across the seam must still be found. This
    builder places the marker so its first ``prefix_in_head`` bytes land at the
    very end of the head region and the remainder spills past 128 KB — so the
    marker is in NEITHER region whole unless the tail overlaps the seam.
    ``prefix_in_head=10`` puts 'blackmagic' in the head and '-design' past it.

    The model keyword is written just after the marker (in the tail) so model
    resolution is exercised too. Returns the card folder path.
    """
    card = _mkdir(os.path.join(root, folder_name or "BMD_seam"))
    marker = b"blackmagic-design"
    head_size = 128 * 1024
    assert 0 < prefix_in_head < len(marker)
    data = bytearray(b"\x00\x00\x00\x18ftypqt  ")
    # Pad so the marker STARTS at (head_size - prefix_in_head): its first
    # prefix_in_head bytes are the last bytes of the head; the rest spills over.
    marker_start = head_size - prefix_in_head
    if marker_start < len(data):
        raise ValueError("prefix_in_head too large for header")
    data += b"\x00" * (marker_start - len(data))
    data += marker
    data += b" " + model + b"\x00"
    data += _FILLER
    _write_bytes(os.path.join(card, f"{reel}.mov"), bytes(data))
    return card


def make_red_dsmc3_card(root, reel="A001", concrete=b"KOMODO",
                        serial=b"", folder_name=None):
    """A RED .R3D whose header contains BOTH the shared platform tag "DSMC3"
    and a CONCRETE model keyword (finding #61).

    DSMC3 is a body PLATFORM tag that both Komodo and V-Raptor report; it must
    NOT win over a concrete model. This writes ``DSMC3 <concrete>`` into the R3D
    header (with an optional serial) so the keyword scan must resolve the
    concrete model, not "DSMC3". Use a concrete keyword LONGER than 5 chars
    (DSMC3 is 5) — e.g. b"KOMODO" (6) — so longest-first matching is decisive.

    Returns the card (.RDM) folder path.
    """
    card = _mkdir(os.path.join(root, folder_name or f"{reel}.RDM"))
    rdc = _mkdir(os.path.join(card, f"{reel}_C001.RDC"))
    head = b"RED2 DSMC3 " + concrete + b"\x00" + serial + b"\x00" + _FILLER
    _write_bytes(os.path.join(rdc, f"{reel}_C001_0101AB_001.R3D"), head)
    return card


def make_fallback_id_card(root, folder_name="CARD_ALPHA",
                          model=b"URSA Cine 12K LF"):
    """A camera card whose CLIP filename yields NO standard card-id, forcing the
    parent-folder-name fallback for card_id (finding #76).

    A ``.braw`` is definitive-by-extension, so it classifies as Blackmagic with
    NO dependence on a structured path. The clip sits DIRECTLY in ``folder_name``
    and is named ``capture.braw`` — no ``A001C001`` / RED card-id pattern — so
    extract_card_id_from_filename() returns None and the engine falls back to the
    clip's immediate parent folder name. Two siblings like
    "CARD_ALPHA"/"CARD_BETA" must then yield DISTINCT card_ids
    (CARDALPHA / CARDBETA), not both truncated to "CARD".

    Returns the card folder path (== the clip's parent).
    """
    card = _mkdir(os.path.join(root, folder_name))
    data = b"\x00\x00\x00\x18ftypbraw" + _FILLER + model + b"\x00" + _FILLER
    _write_bytes(os.path.join(card, "capture.braw"), data)
    return card


# ---------------------------------------------------------------------------
# Apple (iPhone / iPad) — "cardless" phone footage
# ---------------------------------------------------------------------------

def _qt_atom(atype, payload=b""):
    """One QuickTime/ISO atom: 32-bit size + 4-char type + payload."""
    return struct.pack(">I", 8 + len(payload)) + atype + payload


def _qt_largesize_atom(atype, payload=b""):
    """The 64-bit ``largesize`` atom form (size field == 1, then a uint64)."""
    return struct.pack(">I", 1) + atype + struct.pack(">Q", 16 + len(payload)) + payload


def _qt_keys_meta(pairs, iso_fullbox=False):
    """Build a ``meta`` atom carrying keys-style metadata exactly the way the
    iOS Camera app lays it out under ``moov``: ``hdlr`` (mdta), ``keys``
    (ordered reverse-DNS names) and ``ilst`` (1-based index → ``data``).
    ``iso_fullbox=True`` writes the ISO-BMFF flavour (4 bytes version/flags
    before the children) so the parser's dual-layout handling is exercised.
    """
    hdlr = _qt_atom(b"hdlr", b"\x00" * 8 + b"mdta" + b"\x00" * 13)
    keys = _qt_atom(
        b"keys",
        b"\x00" * 4 + struct.pack(">I", len(pairs))
        + b"".join(_qt_atom(b"mdta", k.encode("utf-8")) for k, _v in pairs),
    )
    entries = b""
    for i, (_k, v) in enumerate(pairs, start=1):
        data = _qt_atom(b"data", struct.pack(">I", 1) + struct.pack(">I", 0)
                        + v.encode("utf-8"))
        entries += struct.pack(">I", 8 + len(data)) + struct.pack(">I", i) + data
    ilst = _qt_atom(b"ilst", entries)
    body = hdlr + keys + ilst
    if iso_fullbox:
        body = b"\x00" * 4 + body
    return _qt_atom(b"meta", body)


def make_quicktime_movie_bytes(make="Apple", model="iPhone 15 Pro",
                               software="17.4", moov_first=False,
                               iso_fullbox=False, meta_in_udta=False,
                               largesize_mdat=False, brand=b"qt  ",
                               extra_keys=(), head_marker=b""):
    """Bytes of a minimal atom-structured movie carrying QuickTime keys
    metadata. Defaults mimic an iPhone Camera recording (mdat first, moov at
    the end, QTFF-style meta). The flags switch on the structural variants
    the AppleDetector parser must tolerate. ``make``/``model``/``software``
    set to None omit that key.
    """
    pairs = []
    if make is not None:
        pairs.append(("com.apple.quicktime.make", make))
    if model is not None:
        pairs.append(("com.apple.quicktime.model", model))
    if software is not None:
        pairs.append(("com.apple.quicktime.software", software))
    pairs.append(("com.apple.quicktime.creationdate", "2026-10-12T15:20:44-0400"))
    pairs.extend(extra_keys)
    meta = _qt_keys_meta(pairs, iso_fullbox=iso_fullbox)
    if meta_in_udta:
        meta = _qt_atom(b"udta", meta)
    moov = _qt_atom(b"moov", _qt_atom(b"mvhd", b"\x00" * 100)
                    + _qt_atom(b"trak", b"\x00" * 64) + meta)
    ftyp = _qt_atom(b"ftyp", brand + struct.pack(">I", 0) + brand)
    if head_marker:
        # Arbitrary bytes near the head (inside a `free` atom) — lets a test
        # plant another detector's marker where its head-gate will see it.
        ftyp += _qt_atom(b"free", head_marker)
    mdat_payload = _FILLER * 4
    mdat = (_qt_largesize_atom(b"mdat", mdat_payload) if largesize_mdat
            else _qt_atom(b"mdat", mdat_payload))
    if moov_first:
        return ftyp + moov + mdat
    return ftyp + _qt_atom(b"wide") + mdat + moov


def make_iphone_loose_folder(root, folder_name="Phone Clips",
                             stems=("IMG_0001", "IMG_0002"), ext=".MOV",
                             model="iPhone 15 Pro", **movie_kwargs):
    """A "cardless" phone-footage folder: ``{root}/{folder_name}/IMG_xxxx.MOV``
    files with NO DCIM/reel structure, each carrying iPhone QuickTime keys.
    Extra kwargs go to make_quicktime_movie_bytes. Returns the folder path."""
    folder = _mkdir(os.path.join(root, folder_name))
    data = make_quicktime_movie_bytes(model=model, **movie_kwargs)
    for stem in stems:
        _write_bytes(os.path.join(folder, stem + ext), data)
    return folder


def make_non_apple_quicktime_folder(root, folder_name="Other MOVs",
                                    make="Canon", model="EOS R5",
                                    stems=("MVI_0001",), ext=".MOV"):
    """A folder of atom-structured .MOVs whose QuickTime keys name a NON-Apple
    make/model. Must yield no Apple evidence (and, with no other signal, stay
    unclaimed). Returns the folder path."""
    folder = _mkdir(os.path.join(root, folder_name))
    data = make_quicktime_movie_bytes(make=make, model=model)
    for stem in stems:
        _write_bytes(os.path.join(folder, stem + ext), data)
    return folder


def make_blackmagic_cam_app_folder(root, folder_name="iPhone",
                                   stems=("B001_10121453_C146", "B001_10121454_C147"),
                                   phone="iPhone 18 Pro Max", lens="24mm",
                                   marker_in_head=False):
    """iPhone clips recorded with the **Blackmagic Camera** iOS app, as seen on
    a real drive: NO ``com.apple.quicktime.make`` key; the model key is
    make-prefixed and lens-suffixed ("Apple iPhone 18 Pro Max 24mm");
    ``com.apple.proapps.manufacturer = Apple Inc.``; software "Blackmagic Cam";
    plus ``com.blackmagic-design.*`` keys, which put the literal
    ``blackmagic-design`` marker in the moov (the file tail). With
    ``marker_in_head`` the marker is ALSO planted in the head, where
    BlackmagicDetector's cheap gate would otherwise claim the clip.
    """
    folder = _mkdir(os.path.join(root, folder_name))
    extra = (
        ("com.apple.proapps.manufacturer", "Apple Inc."),
        ("com.apple.proapps.clipID", stems[0]),
        ("com.blackmagic-design.camera.lensType", f"{phone} {lens}"),
        ("com.blackmagic-design.camera.projectName", "paul-test"),
        ("com.blackmagic-design.sensorFPS", "23.98"),
    )
    data = make_quicktime_movie_bytes(
        make=None, model=f"Apple {phone} {lens}",
        software="Blackmagic Cam 3.5.200045", extra_keys=extra,
        head_marker=(b"blackmagic-design" if marker_in_head else b""))
    for stem in stems:
        _write_bytes(os.path.join(folder, stem + ".mov"), data)
    return folder
