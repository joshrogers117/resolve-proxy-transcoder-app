"""
Is a proxy file finished, and how long is it?

A name match is not enough to trust a proxy. A render that crashes or is
stopped, or a copy that is cut off, leaves a same-name file that is big enough
to pass a size check. This reads just the container headers (a few small reads
per file, never the media) to tell a finished proxy from an unfinished one:

  * QuickTime / MP4: every top-level atom fits in the file, there is a `moov`
    (the index QuickTime writes when the render finishes) and an `mdat`, and
    there's a video track. The video track's duration and frame rate are
    returned so callers can compare them with the source clip, and sound tracks are counted (with
    their channels) so a render that silently dropped audio can be flagged.
  * MXF OP1A: there's a header partition and a footer partition (written when
    the render finishes), found through the Random Index Pack at the end of
    the file. Duration isn't read for MXF.

Callers decide what to do with the answer; nothing here deletes anything.
"""

import os
import struct
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Dict, Iterator, Optional, Tuple


@dataclass(frozen=True)
class ProxyProbe:
    complete: bool
    duration_sec: Optional[float] = None   # video track duration, if known
    problem: Optional[str] = None          # why it isn't usable (complete=False)
    # QuickTime/MP4 only (None = not read, e.g. MXF): number of sound tracks
    # and their total channel count.
    audio_tracks: Optional[int] = None
    audio_channels: Optional[int] = None
    # QuickTime/MP4 only: the video track's frame rate (stts + mdhd
    # timescale, snapped to a standard rate), None when it can't be read.
    fps: Optional[float] = None
    raster: Optional[Tuple[int, int]] = None  # coded video width and height
    video_fourcc: Optional[bytes] = None


def _bad(problem: str) -> ProxyProbe:
    return ProxyProbe(False, None, problem)


# Probe results keyed by (absolute path, st_mtime_ns, st_size). A re-rendered,
# rewritten or truncated file changes mtime and/or size and so misses; an
# unchanged file is answered without opening it, which keeps card toggles,
# profile switches and destination refreshes from re-parsing every proxy.
# ProxyProbe is frozen, so sharing a cached instance is safe.
_PROXY_PROBE_CACHE_MAX = 65536
_PROXY_PROBE_CACHE: "OrderedDict[Tuple[str, int, int], ProxyProbe]" = OrderedDict()
_PROXY_PROBE_LOCK = threading.Lock()
# Don't cache negative (incomplete) results for files modified within the last
# 3 s so coarse-mtime filesystems (HFS+ 1 s, FAT/exFAT 2 s, SMB) can't pin a
# stale "bad" result while a file finishes writing in the same tick.
_COARSE_MTIME_WINDOW_SEC = 3.0


def clear_probe_cache() -> None:
    """Forget every cached probe (tests)."""
    with _PROXY_PROBE_LOCK:
        _PROXY_PROBE_CACHE.clear()


def probe_proxy(path) -> ProxyProbe:
    """Inspect a proxy file's container. Never raises for a bad file."""
    ext = os.path.splitext(str(path))[1].lower()
    if ext not in (".mov", ".mp4", ".mxf"):
        return _bad(f"isn't a proxy type the app writes ({ext or 'no extension'})")
    try:
        st = os.stat(str(path))
    except OSError:
        # Unreadable / missing: let the uncached probe produce its message.
        return _probe_uncached(path, ext)
    key = (os.path.abspath(str(path)), st.st_mtime_ns, st.st_size)
    with _PROXY_PROBE_LOCK:
        hit = _PROXY_PROBE_CACHE.get(key)
        if hit is not None:
            _PROXY_PROBE_CACHE.move_to_end(key)
            return hit
    result, cacheable = _probe_uncached_flagged(path, ext)
    if cacheable and (result.complete or abs(time.time() - st.st_mtime) >= _COARSE_MTIME_WINDOW_SEC):
        with _PROXY_PROBE_LOCK:
            _PROXY_PROBE_CACHE[key] = result
            _PROXY_PROBE_CACHE.move_to_end(key)
            while len(_PROXY_PROBE_CACHE) > _PROXY_PROBE_CACHE_MAX:
                _PROXY_PROBE_CACHE.popitem(last=False)
    return result


def _probe_uncached(path, ext: str) -> ProxyProbe:
    return _probe_uncached_flagged(path, ext)[0]


def _probe_uncached_flagged(path, ext: str) -> Tuple[ProxyProbe, bool]:
    """(probe, cacheable). Read errors (OSError) are transient and never cached."""
    try:
        if ext in (".mov", ".mp4"):
            return _probe_quicktime(str(path)), True
        return _probe_mxf(str(path)), True
    except OSError as e:
        return _bad(f"couldn't be read ({e.strerror or e})"), False


def duration_matches(proxy_sec: Optional[float], source_sec: Optional[float],
                     fps: Optional[float]) -> bool:
    """True when the proxy's length matches its source, or when either length
    is unknown (nothing to compare). The tolerance (3 frames, 0.5% or 0.15 s,
    whichever is largest) absorbs rounding, yet a render that stopped early is
    short by far more."""
    if not proxy_sec or not source_sec or source_sec <= 0:
        return True
    frame = 1.0 / fps if fps and fps > 0 else 1.0 / 24
    tolerance = max(3 * frame, 0.005 * source_sec, 0.15)
    return abs(proxy_sec - source_sec) <= tolerance


# A proxy is rendered at the source rate, so any real difference is a wrong
# render. 0.02 fps catches 24 vs 23.976 (0.024 apart) while absorbing
# container rounding such as 23.976 vs 23.98.
FPS_TOLERANCE = 0.02


# Common CFR rates. A source within _STANDARD_RATE_SLOP of one is normal CFR
# footage and must match exactly (24 never passes for 23.976). A source away
# from all of them is variable frame rate (an iPhone's 29.831 average), which
# Resolve renders at the nearest standard rate.
# Also the table a computed fps snaps to (same as media_probe).
_STANDARD_RATES = (
    23.976, 24.0, 25.0, 29.97, 30.0, 47.952, 48.0, 50.0,
    59.94, 60.0, 95.904, 96.0, 100.0, 119.88, 120.0, 239.76, 240.0,
)
_STANDARD_RATE_SLOP = 0.02


def _nearest_standard(fps: float) -> float:
    return min(_STANDARD_RATES, key=lambda r: abs(r - fps))


def _is_standard(fps: float) -> bool:
    return abs(_nearest_standard(fps) - fps) <= _STANDARD_RATE_SLOP + 1e-9


def fps_matches(proxy_fps: Optional[float], source_fps: Optional[float],
                tolerance: float = FPS_TOLERANCE) -> bool:
    """True when the proxy's frame rate matches its source's, or when either
    rate is unknown (nothing to compare).

    CFR source (near a standard rate): strict, within `tolerance`.
    VFR source (away from every standard rate): also accepted when the proxy
    is the standard rate nearest the source (either NTSC or integer flavour:
    29.831 -> 29.97 or 30, never 23.976) within max(3%, 1.5 fps)."""
    if not proxy_fps or not source_fps or proxy_fps <= 0 or source_fps <= 0:
        return True
    p, src = float(proxy_fps), float(source_fps)
    if abs(p - src) <= tolerance + 1e-9:
        return True
    if _is_standard(src) or not _is_standard(p):
        return False
    if abs(p - src) > max(0.03 * src, 1.5):
        return False
    return round(_nearest_standard(p)) == round(_nearest_standard(src))


# ---------------------------------------------------------------------------
# QuickTime / MP4
# ---------------------------------------------------------------------------

_MAX_TOP_LEVEL_ATOMS = 256
_MAX_CHILD_ATOMS = 512


def _be32(b: bytes) -> int:
    return struct.unpack(">I", b)[0]


def _be64(b: bytes) -> int:
    return struct.unpack(">Q", b)[0]


def _atoms(f, start: int, end: int, limit: int) -> Iterator[Tuple[bytes, int, int, int]]:
    """Yield (type, atom_start, body_start, atom_end) for atoms in [start, end).
    Raises ValueError on an atom that doesn't fit, with the reason."""
    off = start
    count = 0
    while off < end and count < limit:
        if end - off < 8:
            raise ValueError("ends in the middle of an atom header")
        f.seek(off)
        hdr = f.read(16)
        if len(hdr) < 8:
            raise ValueError("ends in the middle of an atom header")
        size = _be32(hdr[0:4])
        kind = hdr[4:8]
        body = off + 8
        if size == 1:
            if len(hdr) < 16:
                raise ValueError("ends in the middle of an atom header")
            size = _be64(hdr[8:16])
            body = off + 16
        elif size == 0:
            size = end - off          # "extends to the end of the file"
        if size < body - off:
            raise ValueError(f"has a damaged '{kind.decode('latin-1')}' atom")
        if off + size > end:
            missing = off + size - end
            raise ValueError(
                f"is cut short: its '{kind.decode('latin-1')}' atom is missing "
                f"{missing:,} bytes")
        yield kind, off, body, off + size
        off += size
        count += 1


def _child(f, start: int, end: int, wanted: bytes) -> Optional[Tuple[int, int]]:
    for kind, _a, body, a_end in _atoms(f, start, end, _MAX_CHILD_ATOMS):
        if kind == wanted:
            return body, a_end
    return None


def _mdhd(f, mdhd_body: int) -> Tuple[Optional[int], Optional[int]]:
    """mdhd: version(1) flags(3) then times; returns (timescale, duration)."""
    f.seek(mdhd_body)
    b = f.read(32)
    if len(b) < 24:
        return None, None
    if b[0] == 1:
        if len(b) < 32:
            return None, None
        return _be32(b[20:24]), _be64(b[24:32])
    return _be32(b[12:16]), _be32(b[16:20])


_FPS_SNAP_EPSILON = 0.01
_MAX_STTS_ENTRIES = 65536     # 512 KB: a rendered proxy has one entry


def _snap_fps(fps: float) -> float:
    for rate in _STANDARD_RATES:
        if abs(fps - rate) <= _FPS_SNAP_EPSILON:
            return rate
    return round(fps, 3)


def _video_sample_entry(f, mdia: Tuple[int, int]) -> Tuple[Optional[bytes], Optional[Tuple[int, int]]]:
    minf = _child(f, *mdia, b"minf")
    stbl = minf and _child(f, *minf, b"stbl")
    stsd = stbl and _child(f, *stbl, b"stsd")
    if not stsd or stsd[1] - stsd[0] < 44:
        return None, None
    f.seek(stsd[0])
    header = f.read(44)
    if len(header) != 44 or not _be32(header[4:8]):
        return None, None
    # VisualSampleEntry width and height, including the eight-byte entry header.
    entry_size = _be32(header[8:12])
    if not 36 <= entry_size <= stsd[1] - stsd[0] - 8:
        return None, None
    width, height = struct.unpack_from(">HH", header, 40)
    return header[12:16], (width, height) if width and height else None


def _video_fps(f, mdia: Tuple[int, int], timescale: Optional[int]) -> Optional[float]:
    """Frame rate from the video track's stts (time-to-sample) and the mdhd
    timescale: the modal frame delta over at most _MAX_STTS_ENTRIES
    entries (see below)."""
    if not timescale:
        return None
    minf = _child(f, mdia[0], mdia[1], b"minf")
    stbl = minf and _child(f, minf[0], minf[1], b"stbl")
    stts = stbl and _child(f, stbl[0], stbl[1], b"stts")
    if not stts:
        return None
    f.seek(stts[0])
    hdr = f.read(8)
    if len(hdr) < 8:
        return None
    count = _be32(hdr[4:8])
    if count < 1:
        return None
    readable = min(count, _MAX_STTS_ENTRIES, max(0, (stts[1] - stts[0] - 8) // 8))
    table = f.read(readable * 8)
    entries = len(table) // 8
    if entries < 1:
        return None
    # The modal delta and its +-1 tick neighbours (covering MORE than half
    # the samples) give the rate: a held last frame or a single odd frame
    # can't skew it, while NTSC at a coarse timescale (600: 25/25/25/25/25
    # ... with a 24 or 26 every few frames for 23.976 / 29.97, or 1000 for
    # 30.0 as 33/33/34) averages to the exact rate instead of reading as the
    # mode alone. The weighted average of everything is the fallback.
    by_delta: Dict[int, int] = {}
    samples = total = 0
    for i in range(entries):
        n, delta = _be32(table[i * 8:i * 8 + 4]), _be32(table[i * 8 + 4:i * 8 + 8])
        if not n or not delta:
            continue
        by_delta[delta] = by_delta.get(delta, 0) + n
        samples += n
        total += n * delta
    fps = None
    if by_delta:
        mode, _covered = max(by_delta.items(), key=lambda kv: (kv[1], -kv[0]))
        near = [(d, n) for d, n in by_delta.items() if abs(d - mode) <= 1]
        near_n = sum(n for _, n in near)
        near_ticks = sum(d * n for d, n in near)
        if near_n * 2 > samples and near_ticks:
            fps = timescale * near_n / near_ticks
        elif total:
            fps = samples * timescale / total
    if not fps or not 0 < fps < 1000:
        return None
    return _snap_fps(fps)


# A sound track whose sample entry can't be read is counted as stereo.
_DEFAULT_SOUND_CHANNELS = 2


def _sound_channels(f, mdia: Tuple[int, int]) -> int:
    """Channel count from a sound track's first stsd sample entry
    (mdia/minf/stbl/stsd).

    QuickTime sound sample description v0/v1 (and ISO AudioSampleEntry) keep
    the channel count at byte 24 of the entry (after size, format, 6 reserved,
    data ref index, version, revision, vendor). v2 sets that field to 3 and
    keeps the real count as a uint32 at byte 48. Anything shorter or odd
    falls back to stereo."""
    minf = _child(f, mdia[0], mdia[1], b"minf")
    stbl = minf and _child(f, minf[0], minf[1], b"stbl")
    stsd = stbl and _child(f, stbl[0], stbl[1], b"stsd")
    if not stsd:
        return _DEFAULT_SOUND_CHANNELS
    f.seek(stsd[0])
    hdr = f.read(8)   # version/flags, entry count
    if len(hdr) < 8 or _be32(hdr[4:8]) < 1:
        return _DEFAULT_SOUND_CHANNELS
    entry_start = stsd[0] + 8
    f.seek(entry_start)
    entry = f.read(64)
    if len(entry) < 26:
        return _DEFAULT_SOUND_CHANNELS
    entry_size = _be32(entry[0:4])
    if entry_size < 26 or entry_start + entry_size > stsd[1]:
        return _DEFAULT_SOUND_CHANNELS
    version = struct.unpack(">H", entry[16:18])[0]
    channels = struct.unpack(">H", entry[24:26])[0]
    if version == 2 and len(entry) >= 52 and entry_size >= 52:
        channels = _be32(entry[48:52])
    if not 1 <= channels <= 64:
        return _DEFAULT_SOUND_CHANNELS
    return channels


def _probe_quicktime(path: str) -> ProxyProbe:
    size = os.path.getsize(path)
    if size < 16:
        return _bad("is empty or almost empty")
    with open(path, "rb") as f:
        try:
            top = {kind: (body, a_end)
                   for kind, _a, body, a_end in _atoms(f, 0, size, _MAX_TOP_LEVEL_ATOMS)}
        except ValueError as e:
            return _bad(str(e))
        if b"moov" not in top:
            return _bad("has no movie index (moov), so the render didn't finish")
        if b"mdat" not in top:
            return _bad("has no media data (mdat)")

        moov_body, moov_end = top[b"moov"]
        video_sec: Optional[float] = None
        video_fps: Optional[float] = None
        video_raster: Optional[Tuple[int, int]] = None
        video_fourcc: Optional[bytes] = None
        has_video = False
        audio_tracks = 0
        audio_channels = 0
        try:
            for kind, _a, trak_body, trak_end in _atoms(f, moov_body, moov_end, _MAX_CHILD_ATOMS):
                if kind != b"trak":
                    continue
                mdia = _child(f, trak_body, trak_end, b"mdia")
                if not mdia:
                    continue
                hdlr = _child(f, mdia[0], mdia[1], b"hdlr")
                if not hdlr:
                    continue
                f.seek(hdlr[0])
                hb = f.read(12)
                if len(hb) < 12:
                    continue
                if hb[8:12] == b"soun":
                    audio_tracks += 1
                    try:
                        audio_channels += _sound_channels(f, mdia)
                    except ValueError:   # odd sample table: still a sound track
                        audio_channels += _DEFAULT_SOUND_CHANNELS
                    continue
                if hb[8:12] != b"vide":
                    continue
                has_video = True
                if video_fourcc is None:
                    try:
                        video_fourcc, video_raster = _video_sample_entry(f, mdia)
                    except ValueError:
                        pass
                mdhd = _child(f, mdia[0], mdia[1], b"mdhd")
                if mdhd:
                    timescale, duration = _mdhd(f, mdhd[0])
                    if timescale and duration is not None:
                        d = duration / float(timescale)
                        video_sec = d if video_sec is None else max(video_sec, d)
                    if video_fps is None:
                        try:
                            video_fps = _video_fps(f, mdia, timescale)
                        except ValueError:   # odd sample table: rate unknown
                            video_fps = None
        except ValueError as e:
            return _bad(f"has a damaged movie index: it {e}")
        if not has_video:
            return _bad("has no video track")
        if video_sec is not None and video_sec <= 0:
            return _bad("has an empty video track")
        return ProxyProbe(True, video_sec, None,
                          audio_tracks=audio_tracks, audio_channels=audio_channels,
                          fps=video_fps, raster=video_raster, video_fourcc=video_fourcc)


# ---------------------------------------------------------------------------
# MXF OP1A
# ---------------------------------------------------------------------------

# Partition pack keys: this 13-byte prefix, then kind (0x02 header, 0x03 body,
# 0x04 footer), status, 0x00. The Random Index Pack (RIP) ends every finished
# file and points at each partition; its last 4 bytes are its own length.
_PARTITION_PREFIX = bytes.fromhex("060e2b34020501010d01020101")
_RIP_KEY = bytes.fromhex("060e2b34020501010d01020101110100")
_TAIL_SCAN = 1 << 20


def _ber_length(buf: bytes, off: int) -> Optional[Tuple[int, int]]:
    """(length, bytes used) for a BER length at buf[off]."""
    if off >= len(buf):
        return None
    first = buf[off]
    if first < 0x80:
        return first, 1
    n = first & 0x7F
    if n == 0 or n > 8 or off + 1 + n > len(buf):
        return None
    return int.from_bytes(buf[off + 1:off + 1 + n], "big"), 1 + n


def _is_partition(key: bytes, kind: int) -> bool:
    return len(key) >= 16 and key[:13] == _PARTITION_PREFIX and key[13] == kind


def _probe_mxf(path: str) -> ProxyProbe:
    size = os.path.getsize(path)
    if size < 64:
        return _bad("is empty or almost empty")
    with open(path, "rb") as f:
        if not _is_partition(f.read(16), 0x02):
            return _bad("isn't an MXF file (no header partition)")

        # Preferred: the RIP's last entry is the footer partition.
        f.seek(size - 4)
        rip_len = _be32(f.read(4))
        if 20 <= rip_len <= min(size, _TAIL_SCAN):
            f.seek(size - rip_len)
            rip = f.read(rip_len)
            if rip[:16] == _RIP_KEY:
                ber = _ber_length(rip, 16)
                if ber:
                    length, used = ber
                    entries = rip[16 + used:16 + used + length - 4]
                    if len(entries) >= 12 and len(entries) % 12 == 0:
                        last_offset = _be64(entries[-8:])
                        if last_offset + 16 <= size:
                            f.seek(last_offset)
                            if _is_partition(f.read(16), 0x04):
                                return ProxyProbe(True, None, None)

        # Fallback: a footer partition key somewhere in the tail.
        tail_start = max(0, size - _TAIL_SCAN)
        f.seek(tail_start)
        tail = f.read(size - tail_start)
        pos = tail.find(_PARTITION_PREFIX)
        while pos != -1:
            if pos + 14 <= len(tail) and tail[pos + 13] == 0x04:
                return ProxyProbe(True, None, None)
            pos = tail.find(_PARTITION_PREFIX, pos + 1)
    return _bad("has no footer partition, so the render didn't finish")
