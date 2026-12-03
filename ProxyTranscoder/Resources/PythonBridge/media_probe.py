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
"""

import os
import struct
from dataclasses import dataclass
from typing import Iterator, List, Optional, Tuple

PROBE_EXTENSIONS = frozenset({".mov", ".mp4", ".m4v"})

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
        yield kind, body, atom_end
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


def _probe_quicktime(path: str) -> Optional[MediaMetadata]:
    file_size = os.path.getsize(path)
    if file_size < 16:
        return None
    meta = MediaMetadata()
    audio_channels = 0
    saw_audio = False
    with open(path, "rb") as f:
        moov = None
        for kind, body, a_end in _atoms(f, 0, file_size, _MAX_TOP_LEVEL_ATOMS):
            if kind == b"moov":
                moov = (body, a_end)
                break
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


def probe_media_metadata(path) -> Optional[MediaMetadata]:
    """Container metadata for a .mov/.mp4 file, or None when it can't be read.
    Never raises for a bad file."""
    ext = os.path.splitext(str(path))[1].lower()
    if ext not in PROBE_EXTENSIONS:
        return None
    try:
        return _probe_quicktime(str(path))
    except (OSError, ValueError, struct.error, IndexError):
        return None
