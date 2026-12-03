"""
Local media metadata probe (stdlib only)
========================================

Reads resolution, frame rate, duration, video codec and audio channel count
straight from a QuickTime / MP4 container so the scan can show them before
DaVinci Resolve is ever touched. Like ``proxy_verify``, it walks the atom tree
with small header reads and SEEKS past payloads: ``mdat`` (the media itself) is
never read, and only the few small atoms that describe tracks are loaded
(``tkhd``, ``mdhd``, ``hdlr``, ``stsd``, ``stts``).

``probe_media_metadata`` never raises for a bad file: a truncated, corrupt or
non-QuickTime file returns None (nothing usable) or a MediaMetadata with only
the fields it could read. Callers treat every field as optional.

``probe_sidecar_metadata`` does the same for clips whose container isn't read
here (MXF, Canon CRM) from the small XML sidecars cameras write beside them:
Sony's per-clip NonRealTimeMeta ``{stem}M01.XML``, Sony's card-level
``MEDIAPRO.XML`` (parsed once per card through a caller-supplied cache) and
Canon's per-clip NewsML ``{stem}.XML``. Resolve's own read at preflight stays
authoritative; this only lets the scan show size / rate / length right away.
"""

import os
import re
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

PROBE_EXTENSIONS = frozenset({".mov", ".mp4", ".m4v"})
# Clips whose metadata may come from an XML sidecar instead of the container.
SIDECAR_PROBE_EXTENSIONS = frozenset({".mxf", ".crm"})

_MAX_TOP_LEVEL_ATOMS = 256
_MAX_CHILD_ATOMS = 512
_MAX_SMALL_ATOM = 64 * 1024          # tkhd / mdhd / hdlr / stsd are tiny
_MAX_STTS_BYTES = 1024 * 1024        # VFR phone clips can have long tables

# Standard rates a computed fps snaps to when within this many fps.
_STANDARD_RATES = (
    23.976, 24.0, 25.0, 29.97, 30.0, 47.952, 48.0, 50.0,
    59.94, 60.0, 95.904, 96.0, 100.0, 119.88, 120.0, 239.76, 240.0,
)
_FPS_SNAP_EPSILON = 0.01

CODEC_NAMES = {
    "avc1": "H.264",
    "avc3": "H.264",
    "hvc1": "H.265",
    "hev1": "H.265",
    "apch": "ProRes 422 HQ",
    "apcn": "ProRes 422",
    "apcs": "ProRes 422 LT",
    "apco": "ProRes 422 Proxy",
    "ap4h": "ProRes 4444",
    "ap4x": "ProRes 4444 XQ",
    "aprn": "ProRes RAW",
    "aprh": "ProRes RAW HQ",
    "AVdn": "DNxHD/HR",
    "AVdh": "DNxHR",
    "mp4v": "MPEG-4",
    "jpeg": "Motion JPEG",
    "av01": "AV1",
}


@dataclass
class MediaMetadata:
    width: Optional[int] = None
    height: Optional[int] = None
    duration_sec: Optional[float] = None
    fps: Optional[float] = None
    codec: Optional[str] = None
    fourcc: Optional[str] = None
    audio_channels: Optional[int] = None

    def is_empty(self) -> bool:
        return all(v is None for v in (self.width, self.height, self.duration_sec,
                                        self.fps, self.codec, self.audio_channels))


def _be16(b: bytes, off: int) -> int:
    return struct.unpack(">H", b[off:off + 2])[0]


def _be32(b: bytes, off: int = 0) -> int:
    return struct.unpack(">I", b[off:off + 4])[0]


def _be64(b: bytes, off: int = 0) -> int:
    return struct.unpack(">Q", b[off:off + 8])[0]


def _atoms(f, start: int, end: int, limit: int) -> Iterator[Tuple[bytes, int, int]]:
    """Yield (type, body_start, atom_end) for sibling atoms in [start, end).
    Stops quietly at anything malformed (this is a best-effort reader)."""
    for kind, _off, body, atom_end in _atoms_at(f, start, end, limit):
        yield kind, body, atom_end


def _atoms_at(f, start: int, end: int, limit: int) -> Iterator[Tuple[bytes, int, int, int]]:
    """_atoms plus each atom's start offset: (type, atom_start, body_start, atom_end)."""
    off, count = start, 0
    while off + 8 <= end and count < limit:
        f.seek(off)
        hdr = f.read(16)
        if len(hdr) < 8:
            return
        size = _be32(hdr)
        kind = hdr[4:8]
        body = off + 8
        if size == 1:
            if len(hdr) < 16:
                return
            size = _be64(hdr, 8)
            body = off + 16
        elif size == 0:
            size = end - off
        if size < body - off:
            return
        atom_end = min(off + size, end)
        yield kind, off, body, atom_end
        off += size
        count += 1


def _child(f, start: int, end: int, wanted: bytes) -> Optional[Tuple[int, int]]:
    for kind, body, a_end in _atoms(f, start, end, _MAX_CHILD_ATOMS):
        if kind == wanted:
            return body, a_end
    return None


def _read(f, body: int, a_end: int, cap: int) -> bytes:
    f.seek(body)
    return f.read(max(0, min(a_end - body, cap)))


def _snap_fps(fps: float) -> float:
    for rate in _STANDARD_RATES:
        if abs(fps - rate) <= _FPS_SNAP_EPSILON:
            return rate
    return round(fps, 3)


def _parse_mdhd(b: bytes) -> Tuple[Optional[int], Optional[int]]:
    """(timescale, duration) from an mdhd body."""
    if len(b) < 4:
        return None, None
    version = b[0]
    if version == 1:
        if len(b) < 32:
            return None, None
        return _be32(b, 20), _be64(b, 24)
    if len(b) < 20:
        return None, None
    return _be32(b, 12), _be32(b, 16)


def _parse_tkhd_size(b: bytes) -> Tuple[Optional[int], Optional[int]]:
    """Display width/height (16.16 fixed) from a tkhd body."""
    off = 88 if (b and b[0] == 1) else 76
    if len(b) < off + 8:
        return None, None
    w = _be32(b, off) >> 16
    h = _be32(b, off + 4) >> 16
    return (w or None), (h or None)


def _first_sample_entry(stsd: bytes) -> Optional[Tuple[str, bytes]]:
    """(fourcc, entry bytes) of the first stsd sample description."""
    if len(stsd) < 16 or _be32(stsd, 4) < 1:
        return None
    size = _be32(stsd, 8)
    if size < 16:
        return None
    entry = stsd[8:8 + size]
    return entry[4:8].decode("latin-1"), entry


_MAX_AUDIO_CHANNELS = 64


def _audio_entry_channels(entry: bytes) -> Optional[int]:
    if len(entry) < 26:
        return None
    version = _be16(entry, 16)
    if version == 2 and len(entry) >= 52:
        ch = _be32(entry, 48)
    else:
        ch = _be16(entry, 24)
    # Same bound as proxy_verify._sound_channels: a corrupt or hostile header
    # can't claim thousands of channels (it would size the audio estimate and
    # the mono_tracks mapping).
    return ch if 1 <= ch <= _MAX_AUDIO_CHANNELS else None


def _stts_fps(stts: bytes, timescale: int) -> Optional[float]:
    if len(stts) < 8 or not timescale:
        return None
    count = _be32(stts, 4)
    samples = total = 0
    off = 8
    read_entries = 0
    while read_entries < count and off + 8 <= len(stts):
        n, delta = _be32(stts, off), _be32(stts, off + 4)
        samples += n
        total += n * delta
        off += 8
        read_entries += 1
    if read_entries < count:
        # Table cut off by the read cap: the first delta is the nominal rate.
        first_delta = _be32(stts, 12) if len(stts) >= 16 else 0
        return timescale / first_delta if first_delta else None
    if not samples or not total:
        return None
    return samples * timescale / total


def _locate_moov(f, path: str, file_size: int,
                 moov_cache: Optional[dict]) -> Optional[Tuple[int, int]]:
    """(body_start, atom_end) of the top-level ``moov``, or None.

    ``moov_cache`` is the scan context's 'qt_moov_cache', shared with the
    detectors' QuickTime readers: {path: (file_size, (offset, header_len,
    size) | None)}. Both top-level walks stop and clamp identically, so a
    location found by either one is the one the other would find."""
    if moov_cache is not None:
        hit = moov_cache.get(path)
        if hit is not None and hit[0] == file_size and hit[1] is not None:
            off, hlen, size = hit[1]
            return off + hlen, off + size
    moov = entry = None
    for kind, off, body, a_end in _atoms_at(f, 0, file_size, _MAX_TOP_LEVEL_ATOMS):
        if kind == b"moov":
            moov = (body, a_end)
            # Same shape the detectors store: (offset, header_len, size).
            entry = (off, body - off, a_end - off)
            break
    if moov_cache is not None:
        moov_cache[path] = (file_size, entry)
    return moov


def _probe_quicktime(path: str, moov_cache: Optional[dict] = None) -> Optional[MediaMetadata]:
    file_size = os.path.getsize(path)
    if file_size < 16:
        return None
    meta = MediaMetadata()
    audio_channels = 0
    saw_audio = False
    with open(path, "rb") as f:
        moov = _locate_moov(f, path, file_size, moov_cache)
        if moov is None:
            return None
        for kind, tbody, tend in _atoms(f, moov[0], moov[1], _MAX_CHILD_ATOMS):
            if kind != b"trak":
                continue
            mdia = _child(f, tbody, tend, b"mdia")
            if mdia is None:
                continue
            hdlr = _child(f, mdia[0], mdia[1], b"hdlr")
            handler = _read(f, *hdlr, cap=32)[8:12] if hdlr else b""
            stbl = None
            minf = _child(f, mdia[0], mdia[1], b"minf")
            if minf is not None:
                stbl = _child(f, minf[0], minf[1], b"stbl")
            stsd = _child(f, stbl[0], stbl[1], b"stsd") if stbl else None
            entry = _first_sample_entry(_read(f, *stsd, cap=_MAX_SMALL_ATOM)) if stsd else None

            if handler == b"soun":
                saw_audio = True
                if entry is not None:
                    audio_channels += _audio_entry_channels(entry[1]) or 0
                continue
            if handler != b"vide" or meta.fourcc is not None:
                continue  # only the first video track describes the clip

            if entry is not None:
                fourcc, data = entry
                meta.fourcc = fourcc
                printable = fourcc.strip() and all(32 <= ord(c) < 127 for c in fourcc)
                meta.codec = CODEC_NAMES.get(fourcc) or (fourcc.strip() if printable else None)
                if len(data) >= 36:
                    w, h = _be16(data, 32), _be16(data, 34)
                    if w and h:
                        meta.width, meta.height = w, h
            tkhd = _child(f, tbody, tend, b"tkhd")
            if tkhd is not None and (meta.width is None or meta.height is None):
                w, h = _parse_tkhd_size(_read(f, *tkhd, cap=_MAX_SMALL_ATOM))
                if w and h:
                    meta.width, meta.height = w, h
            mdhd = _child(f, mdia[0], mdia[1], b"mdhd")
            timescale = None
            if mdhd is not None:
                timescale, duration = _parse_mdhd(_read(f, *mdhd, cap=64))
                if timescale and duration:
                    meta.duration_sec = duration / timescale
            stts = _child(f, stbl[0], stbl[1], b"stts") if stbl else None
            if stts is not None and timescale:
                fps = _stts_fps(_read(f, *stts, cap=_MAX_STTS_BYTES), timescale)
                if fps and 0 < fps < 1000:
                    meta.fps = _snap_fps(fps)
    if saw_audio:
        meta.audio_channels = audio_channels or None
    elif meta.fourcc is not None:
        meta.audio_channels = 0  # a video file with no sound track
    return None if meta.is_empty() else meta


def probe_media_metadata(path, moov_cache: Optional[dict] = None) -> Optional[MediaMetadata]:
    """Container metadata for a .mov/.mp4 file, or None when it can't be read.
    Never raises for a bad file."""
    ext = os.path.splitext(str(path))[1].lower()
    if ext not in PROBE_EXTENSIONS:
        return None
    try:
        return _probe_quicktime(str(path), moov_cache)
    except (OSError, ValueError, struct.error, IndexError):
        return None



# ---------------------------------------------------------------------------
# XML sidecars (Sony NonRealTimeMeta / MEDIAPRO, Canon NewsML)
# ---------------------------------------------------------------------------

_MAX_CLIP_XML_BYTES = 512 * 1024        # per-clip sidecars are a few KB
_MAX_MEDIAPRO_BYTES = 8 * 1024 * 1024   # one <Material> per clip on the card
_MEDIAPRO_LEVELS = 3                    # Venice: card/Clip/<stem>/<stem>.mxf
_MEDIAPRO_CACHE_KEY = "_sidecar_mediapro_cache"
_MAX_SIDECAR_DIM = 16384

# Sony videoType / videoCodec raster tokens whose size isn't spelled out.
# Checked against a real Venice 2 card (M01 VideoLayout 8640 x 5760).
_SONY_RASTER_TOKENS = {
    "8.6k_3:2": (8640, 5760),
}


def _local(tag) -> str:
    """Element/attribute name without its namespace, casefolded."""
    tag = str(tag or "")
    return tag.rsplit("}", 1)[-1].casefold()


def _attrs(el) -> Dict[str, str]:
    return {_local(k): str(v) for k, v in el.attrib.items()}


_XML_UNSAFE_RE = re.compile(rb"<!\s*(doctype|entity)", re.IGNORECASE)


def _xml_is_safe(data: bytes) -> bool:
    """Plain UTF-8 XML with no DTD: no NUL bytes, no UTF-16/32 byte order
    mark (an encoding that would hide a DOCTYPE from the byte check), and no
    <!DOCTYPE / <!ENTITY declarations (entity-expansion DoS)."""
    if b"\x00" in data or data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    return _XML_UNSAFE_RE.search(data) is None


def _parse_xml(path: Path, cap: int):
    """Root element of a small XML file, or None (missing, too big, bad)."""
    try:
        if path.stat().st_size > cap:
            return None
        with open(path, "rb") as fh:
            data = fh.read(cap + 1)
        if len(data) > cap or not _xml_is_safe(data):
            return None   # never expand entities from an untrusted card
        return ET.fromstring(data)
    except (OSError, ET.ParseError, ValueError):
        return None


def _to_float(value) -> Optional[float]:
    try:
        v = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def _to_int(value) -> Optional[int]:
    v = _to_float(value)
    return int(v) if v is not None and v.is_integer() else None


def parse_sony_fps(text) -> Optional[float]:
    """Sony rate tokens: '23.98p' -> 23.976, '29.97p' -> 29.97, '24p' -> 24.0,
    '59.94i' -> 29.97 (two fields a frame). None for anything else."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([pPiI]?)\s*", str(text or ""))
    if not m:
        return None
    fps = float(m.group(1))
    if m.group(2).lower() == "i" and fps >= 45.0:
        fps /= 2.0    # field rate (59.94i / 50i); 29.97i / 25i are frame rates
    if not 0 < fps < 1000:
        return None
    for rate in _STANDARD_RATES:   # 23.98 -> 23.976, 47.95 -> 47.952 ...
        if abs(fps - rate) <= 0.006:
            return rate
    return _snap_fps(fps)


_SONY_RASTER_RE = re.compile(
    r"(?=(?<![A-Za-z0-9])(\d{3,5})[_x](\d{3,5})(?![A-Za-z0-9]))")
_CHROMA_TOKENS = {420, 422, 444}


def _sony_raster(video_type: str) -> Tuple[Optional[int], Optional[int]]:
    """(width, height) from a Sony videoCodec/videoType: '3840_2160' style
    pairs, or a known token such as 8.6K_3:2."""
    text = str(video_type or "")
    # Overlapping matches (lookahead), so '422_1920_1080' still finds
    # 1920_1080 after skipping the 4:2:2 chroma token pair.
    for m in _SONY_RASTER_RE.finditer(text):
        w, h = int(m.group(1)), int(m.group(2))
        if w in _CHROMA_TOKENS or h in _CHROMA_TOKENS:
            continue
        if not (640 <= w <= _MAX_SIDECAR_DIM and 360 <= h <= _MAX_SIDECAR_DIM):
            continue
        if 0.4 <= w / h <= 4.5:
            return w, h
    low = text.casefold()
    for token, size in _SONY_RASTER_TOKENS.items():
        if token in low:
            return size
    return None, None


def sony_codec_label(video_type) -> Optional[str]:
    """A readable codec from a Sony videoCodec/videoType:
    'F55_X-OCN_ST_8.6K_3:2' -> 'X-OCN ST', 'AVC_3840_2160_HP@L51' -> 'H.264',
    'HEVC_...' -> 'H.265', 'F55_RAW_...' -> 'RAW'. None when empty."""
    text = str(video_type or "").strip()
    if not text:
        return None
    up = text.upper()
    m = re.search(r"X-?OCN[_ -]?(ST|LT|XT|STD)?", up)
    if m:
        return f"X-OCN {m.group(1)}" if m.group(1) else "X-OCN"
    if "HEVC" in up:
        return "H.265"
    if "AVC" in up:
        return "H.264"
    if "PRORES" in up:
        return "ProRes"
    if "RAW" in up:
        return "RAW"
    cleaned = re.sub(r"[^A-Za-z0-9 ._:@+-]", "", text)[:40]
    return cleaned or None


def _sane_channels(n: Optional[int]) -> Optional[int]:
    return n if n is not None and 0 <= n <= _MAX_AUDIO_CHANNELS else None


def _sane_dims(w, h) -> Tuple[Optional[int], Optional[int]]:
    if w and h and 0 < w <= _MAX_SIDECAR_DIM and 0 < h <= _MAX_SIDECAR_DIM:
        return w, h
    return None, None


def _find_child_file(folder: Path, names) -> Optional[Path]:
    for name in names:
        candidate = folder / name
        if candidate.is_file():
            return candidate
    return None


_NRT_SKIP_SUBTREES = ("substream", "proxy", "subclip")


def _iter_pruned(el, skip_names):
    """el and its descendants, depth-first in document order, skipping any
    subtree whose element name contains one of skip_names."""
    stack = [el]
    while stack:
        node = stack.pop()
        name = _local(node.tag)
        if node is not el and any(k in name for k in skip_names):
            continue
        yield node
        stack.extend(reversed(list(node)))


def _sony_nrt_metadata(clip: Path) -> Optional[MediaMetadata]:
    """Sony per-clip NonRealTimeMeta {stem}M01.XML. The main clip's values
    win: a later <SubStream> / proxy description never overwrites them."""
    xml = _find_child_file(clip.parent, (f"{clip.stem}M01.XML", f"{clip.stem}M01.xml"))
    root = _parse_xml(xml, _MAX_CLIP_XML_BYTES) if xml else None
    if root is None or _local(root.tag) != "nonrealtimemeta":
        return None
    meta = MediaMetadata()
    frames = None
    width = height = None
    layout_seen = False
    for el in _iter_pruned(root, _NRT_SKIP_SUBTREES):
        name = _local(el.tag)
        a = _attrs(el)
        if name == "duration" and frames is None:
            frames = _to_int(a.get("value"))
        elif name == "videoframe":
            if meta.fps is None:
                meta.fps = parse_sony_fps(a.get("formatfps") or a.get("capturefps"))
            codec = a.get("videocodec")
            if codec and meta.codec is None:
                meta.codec = sony_codec_label(codec)
                if width is None:
                    width, height = _sony_raster(codec)
        elif name == "videolayout" and not layout_seen:
            w, h = _to_int(a.get("pixel")), _to_int(a.get("numofverticalline"))
            if w and h:
                width, height = w, h     # the layout beats the codec's raster
                layout_seen = True
        elif name == "audioformat" and meta.audio_channels is None:
            meta.audio_channels = _sane_channels(_to_int(a.get("numofchannel")))
    meta.width, meta.height = _sane_dims(width, height)
    if frames and frames > 0 and meta.fps:
        meta.duration_sec = frames / meta.fps
    return None if meta.is_empty() else meta


def _path_key(p) -> str:
    return os.path.normcase(os.path.realpath(str(p))).casefold()


def _parse_mediapro(path: Path) -> Dict[str, Dict]:
    """MEDIAPRO.XML <Material> attributes, indexed two ways:
    'paths' {resolved clip path key: attrs} for uris with a folder part
    (resolved against the MEDIAPRO's own folder), and 'names' {file name
    (casefolded): attrs} for bare-name uris only."""
    root = _parse_xml(path, _MAX_MEDIAPRO_BYTES)
    out: Dict[str, Dict] = {"paths": {}, "names": {}}
    if root is None or _local(root.tag) != "mediaprofile":
        return out
    base = path.parent
    for el in root.iter():
        if _local(el.tag) != "material":
            continue
        a = _attrs(el)
        uri = (a.get("uri") or "").replace("\\", "/").strip()
        if not uri:
            continue
        parts = [x for x in uri.split("/") if x not in ("", ".")]
        if not parts or ".." in parts:
            continue
        if len(parts) == 1:
            out["names"].setdefault(parts[0].casefold(), a)
        else:
            out["paths"].setdefault(_path_key(base.joinpath(*parts)), a)
    return out


def _mediapro_entry(clip: Path, context: Optional[dict]) -> Optional[Dict[str, str]]:
    """The MEDIAPRO.XML <Material> for this clip, from the nearest MEDIAPRO
    within _MEDIAPRO_LEVELS folders up. Parsed once per folder (cache in
    `context`), not once per clip. A uri with a folder part must resolve to
    THIS clip (two offloads in one tree can share clip names); only a bare
    file-name uri matches by name."""
    cache = None
    if context is not None:
        cache = context.setdefault(_MEDIAPRO_CACHE_KEY, {})
    folder = clip.parent
    clip_key = None
    for _ in range(_MEDIAPRO_LEVELS):
        key = str(folder)
        if cache is not None and key in cache:
            table = cache[key]
        else:
            mp = _find_child_file(folder, ("MEDIAPRO.XML", "MEDIAPRO.xml", "mediapro.xml"))
            table = _parse_mediapro(mp) if mp else None
            if cache is not None:
                cache[key] = table
        if table is not None:
            if clip_key is None:
                clip_key = _path_key(clip)
            hit = table["paths"].get(clip_key)
            if hit is not None:
                return hit
            return table["names"].get(clip.name.casefold())
        if folder.parent == folder:
            break
        folder = folder.parent
    return None


def _sony_mediapro_metadata(clip: Path, context: Optional[dict]) -> Optional[MediaMetadata]:
    a = _mediapro_entry(clip, context)
    if not a:
        return None
    meta = MediaMetadata()
    meta.fps = parse_sony_fps(a.get("fps"))
    video_type = a.get("videotype") or ""
    meta.codec = sony_codec_label(video_type)
    meta.width, meta.height = _sane_dims(*_sony_raster(video_type))
    meta.audio_channels = _sane_channels(_to_int(a.get("ch")))
    frames = _to_int(a.get("dur"))
    if frames and frames > 0 and meta.fps:
        meta.duration_sec = frames / meta.fps
    return None if meta.is_empty() else meta


_TIMECODE_RE = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})[:;.](\d{1,3})$")


def _canon_duration(value: str, unit: str, fps: Optional[float]) -> Optional[float]:
    value = str(value or "").strip()
    if not value:
        return None
    m = _TIMECODE_RE.match(value)
    if m:
        if not fps:
            return None
        h, mi, sec, fr = (int(g) for g in m.groups())
        return h * 3600 + mi * 60 + sec + fr / fps
    v = _to_float(value)
    if v is None or v <= 0:
        return None
    unit = unit.casefold()
    if "editunit" in unit or "frame" in unit:
        return v / fps if fps else None
    if "millisec" in unit or unit.endswith(":ms"):
        return v / 1000.0
    return v   # NewsML-G2 default unit: seconds


_NEWSML_ROOTS = {"newsitem", "newsmessage", "catalog", "clipmetadata"}


def _newsml_href_name(a: dict) -> str:
    """The casefolded file name a NewsML href points at ('' when none)."""
    return (a.get("href") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()


def _newsml_skipped(el, clip_name_cf: str = "") -> bool:
    """A <remoteContent> describing a proxy / thumbnail / still, not the clip
    (by rendition, content type, or an href naming a proxy file other than
    the clip itself). Skipping it prunes its <video>/<audio> children too."""
    if _local(el.tag) != "remotecontent":
        return False
    a = _attrs(el)
    rendition = (a.get("rendition") or "").casefold()
    if any(k in rendition for k in ("lowres", "thumbnail", "proxy")):
        return True
    href = _newsml_href_name(a)
    if href and "proxy" in href and href != clip_name_cf:
        return True
    return (a.get("contenttype") or "").casefold().startswith("image/")


def _canon_newsml_metadata(clip: Path) -> Optional[MediaMetadata]:
    """Canon per-clip NewsML(-G2) {stem}.XML: the main rendition's
    remoteContent attributes (width, height, videoframerate, duration +
    durationunit, audiochannels, videocodec), or <video>/<audio> elements.
    Only a NewsML-shaped root is read, and proxy / thumbnail / image
    renditions (with everything inside them) are skipped."""
    xml = _find_child_file(clip.parent, (f"{clip.stem}.XML", f"{clip.stem}.xml"))
    root = _parse_xml(xml, _MAX_CLIP_XML_BYTES) if xml else None
    if root is None or _local(root.tag) not in _NEWSML_ROOTS:
        return None
    clip_name_cf = clip.name.casefold()
    candidates = []
    stack = [root]
    walk = []
    while stack:
        node = stack.pop()
        if _newsml_skipped(node, clip_name_cf):
            continue
        walk.append(node)
        stack.extend(reversed(list(node)))
    for el in walk:
        name = _local(el.tag)
        if name not in ("remotecontent", "video", "audio", "contentmeta"):
            continue
        a = _attrs(el)
        # Children's text counts too: <video><width>3840</width>...</video>.
        for child in list(el):
            text = (child.text or "").strip()
            if text and _local(child.tag) not in a:
                a[_local(child.tag)] = text
        rendition = (a.get("rendition") or "").casefold()
        href = _newsml_href_name(a)
        if "lowres" in rendition or (href and "proxy" in href and href != clip_name_cf):
            continue   # the in-camera proxy's rendition, not this clip
        rank = 0 if href == clip_name_cf else (1 if "highres" in rendition else 2)
        candidates.append((rank, name, a))
    if not candidates:
        return None
    candidates.sort(key=lambda c: c[0])
    meta = MediaMetadata()
    duration = unit = None
    for _rank, name, a in candidates:
        if meta.fps is None:
            meta.fps = parse_sony_fps(a.get("videoframerate") or a.get("framerate")
                                      or a.get("frameratevalue"))
        if meta.width is None:
            meta.width, meta.height = _sane_dims(_to_int(a.get("width")),
                                                 _to_int(a.get("height")))
        if meta.audio_channels is None:
            ch = a.get("audiochannels") or (a.get("channels") if name == "audio" else None)
            meta.audio_channels = _sane_channels(_to_int(ch))
        if meta.codec is None:
            codec = a.get("videocodec") or (a.get("codec") if name == "video" else None)
            if codec:
                meta.codec = re.sub(r"[^A-Za-z0-9 ._:@+-]", "", codec)[:40] or None
        if duration is None and a.get("duration"):
            duration, unit = a.get("duration"), a.get("durationunit") or ""
    if duration is not None:
        meta.duration_sec = _canon_duration(duration, unit or "", meta.fps)
    return None if meta.is_empty() else meta


def _merge(into: Optional[MediaMetadata], other: Optional[MediaMetadata]) -> Optional[MediaMetadata]:
    if into is None:
        return other
    if other is not None:
        for attr in ("width", "height", "duration_sec", "fps", "codec", "audio_channels"):
            if getattr(into, attr) is None and getattr(other, attr) is not None:
                setattr(into, attr, getattr(other, attr))
    return into


def probe_sidecar_metadata(path, context: Optional[dict] = None) -> Optional[MediaMetadata]:
    """Metadata from the XML sidecars a camera writes beside a clip: Sony
    {stem}M01.XML first, gaps filled from the card's MEDIAPRO.XML (cached in
    `context` per folder), then Canon's NewsML {stem}.XML. None when no
    sidecar says anything. Never raises."""
    try:
        clip = Path(path)
        meta = _sony_nrt_metadata(clip)
        if meta is None or any(getattr(meta, a) is None for a in
                               ("width", "fps", "duration_sec", "audio_channels")):
            meta = _merge(meta, _sony_mediapro_metadata(clip, context))
        if meta is None:
            meta = _canon_newsml_metadata(clip)
        return meta
    except Exception:   # a sidecar must never break the scan
        return None
