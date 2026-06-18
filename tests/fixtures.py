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
"""

import os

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


# ---------------------------------------------------------------------------
# Sony
# ---------------------------------------------------------------------------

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
