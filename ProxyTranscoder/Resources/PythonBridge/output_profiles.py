"""
Output profiles: the format, codec, bitrate and size proxies are rendered with.

A profile is plain data, one flat JSON object. Built-in profiles live here,
user profiles live in a JSON file (`profiles_path()`), and the Swift editor
builds new ones from the codec list Resolve itself reports.

Flexibility comes from asking Resolve instead of hard-coding it. Format and
codec ids are whatever `GetRenderFormats()` / `GetRenderCodecs()` return on
this machine, matched tolerantly (id or description, ignoring case and
punctuation). A codec a future Resolve adds works without code changes, and a
codec this machine lacks is caught at preflight instead of Resolve quietly
rendering with whatever the loaded preset had.

What a profile can NOT change, because Premiere relinking and our post-render
verification depend on it: one file per source clip named after the source
stem (an optional fixed prefix/suffix is added by renaming verified files,
see `expected_proxy_stem`), unique filenames off, the source frame rate, and
the source aspect ratio (resolution only ever scales down, evenly).

No Resolve import here: functions that talk to Resolve take the project
object, so everything is testable with a fake.
"""

import json
import logging
import os
import re
import tempfile
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

log = logging.getLogger("output_profiles")

PROFILES_FILE_VERSION = 1
DEFAULT_PROFILE_ID = "builtin.h264-auto"
EMOTION_STUDIOS_PROFILE_ID = "builtin.emotion-studios"
BUILTIN_PREFIX = "builtin."


class ProfileError(ValueError):
    """The profile is invalid, or this Resolve can't render it."""


class ProfileUnverifiable(RuntimeError):
    """Resolve didn't report its formats/codecs, so the profile can't be checked."""


def _norm(value) -> str:
    """Lowercase alphanumerics only: 'Apple ProRes 422 Proxy' -> 'appleprores422proxy'."""
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


# ---------------------------------------------------------------------------
# Containers
# ---------------------------------------------------------------------------

# Containers a proxy may be written in. Each writes ONE file per clip whose stem
# is the source stem. Left out on purpose: image sequences (a file per frame),
# MXF OP-Atom (a file per track, suffixed _V01/_A01), MKV (Premiere can't
# import it). Matching uses the normalized Resolve id OR label, because Resolve
# ids aren't file extensions (e.g. 'mxf_op1a').
@dataclass(frozen=True)
class _Container:
    key: str            # canonical key used in built-ins and by default
    label: str
    extension: str      # what Resolve writes, which detection/verification look for
    aliases: Tuple[str, ...]
    network_optimization: bool  # Resolve's "NetworkOptimization" (moov atom first)


_CONTAINERS = (
    _Container("mov", "QuickTime", ".mov", ("mov", "quicktime"), True),
    _Container("mp4", "MP4", ".mp4", ("mp4", "mpeg4"), True),
    _Container("mxf_op1a", "MXF OP1A", ".mxf", ("mxfop1a",), False),
)

# Every extension a proxy can have, whatever profile made it. Existing-proxy
# detection and cleanup use the union so switching profiles never makes a card
# that is already proxied look un-proxied.
PROXY_OUTPUT_EXTENSIONS = frozenset(c.extension for c in _CONTAINERS)


def _container_for(format_id: str, format_label: str = "") -> Optional[_Container]:
    if "atom" in _norm(format_id) or "atom" in _norm(format_label):
        return None
    keys = {_norm(format_id), _norm(format_label)} - {""}
    for c in _CONTAINERS:
        if keys & set(c.aliases):
            return c
    return None


# ---------------------------------------------------------------------------
# Codec families
# ---------------------------------------------------------------------------

LONG_GOP_FAMILIES = frozenset({"h264", "h265"})


def codec_family(codec_id: str, codec_label: str = "") -> str:
    """'h264' | 'h265' | 'prores' | 'dnxhr' | 'dnxhd' | 'other'.

    Only long-GOP codecs (H.264/H.265) take a bitrate. ProRes and DNx are
    fixed-rate: their data rate comes from the flavour and the frame size.
    """
    s = f"{codec_id} {codec_label}".casefold()
    if "prores" in s:
        return "prores"
    if "dnxhr" in s:
        return "dnxhr"
    if "dnxhd" in s:
        return "dnxhd"
    if "intra" in s:
        return "other"   # AVC-Intra, XAVC Intra, FFV1 Intra: fixed-rate classes
    if re.search(r"h\.?\s?265|hevc", s):
        return "h265"
    if re.search(r"h\.?\s?264|\bavc\b", s):
        return "h264"
    return "other"


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

# No "quality" mode: Resolve 21.2 refuses every VideoQuality word (Least..Best)
# for H.264/H.265 (checked live 2026-11-10); only 0 and kbps are accepted.
BITRATE_MODES = ("auto", "fixed")
ENCODING_PROFILES = {
    "h264": ("Baseline", "Main", "High"),
    "h265": ("Main", "Main10"),
}
# Divisor resolutions keep the old behaviour; "fit" ones scale DOWN to fit a
# box (never up), aspect kept; "custom" fits max_width x max_height.
RESOLUTIONS = {"source": 1, "half": 2, "quarter": 4}
FIT_BOXES = {"fit_1080p": (1920, 1080), "fit_720p": (1280, 720)}
RESOLUTION_MODES = ("source", "half", "quarter", "fit_1080p", "fit_720p", "custom")
MIN_CUSTOM_DIM = 64
MAX_CUSTOM_DIM = 8192
AUDIO_CODECS = ("auto", "aac", "lpcm")
# same_as_source: leave Resolve's clip audio mapping alone; mono_tracks: every
# embedded channel on its own mono track (Premiere-safe); ch1_2_mono: only
# channels 1 and 2, each on its own mono track (drops the empty scratch
# channels 3-8 many cinema bodies record); stereo: one stereo track from
# ch 1-2; none: no audio (ExportAudio off).
AUDIO_CHANNEL_MODES = ("same_as_source", "mono_tracks", "ch1_2_mono", "stereo", "none")
# Modes that rewrite each clip's Resolve audio mapping before the timeline.
MAPPED_AUDIO_CHANNEL_MODES = frozenset({"mono_tracks", "ch1_2_mono", "stereo"})
# none: raw/log proxies (default). sidecar: the per-clip .cube a camera writes
# beside the clip (Sony Venice/BURANO {stem}L01.cube). custom: one LUT file
# chosen by the user, applied to every clip.
LUT_MODES = ("none", "sidecar", "custom")
LUT_EXTENSIONS = (".cube", ".3dl", ".ilut", ".olut")
MAX_LUT_PATH = 512
# fit: scale into the box keeping the source aspect (Premiere attaches the
# proxy). pad: render the exact box size, letterboxed/pillarboxed (dailies).
SCALE_MODES = ("fit", "pad")
AUDIO_BIT_DEPTHS = (0, 16, 24)          # 0 = Resolve's default
AUDIO_SAMPLE_RATES = (0, 44100, 48000)  # 0 = Resolve's default
DATA_BURN_IN_VALUES = ("", "None", "Same as project")
MIN_KBPS = 500
MAX_KBPS = 400_000

_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# Prefix/suffix become part of a file name: no separators, no traversal.
_AFFIX_RE = re.compile(r"^[A-Za-z0-9._-]{0,32}$")
_RESOLVE_TOKEN_RE = re.compile(r"^[A-Za-z0-9 _.+-]{1,64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class OutputProfile:
    id: str
    name: str
    format: str                 # Resolve render format id, e.g. "mov"
    codec: str                  # Resolve render codec id, e.g. "H264"
    codec_label: str = ""       # Resolve's description ("H.264"); a fallback match
    bitrate_mode: str = "auto"  # auto | fixed | source_height (studio mode)
    bitrate_kbps: int = 0       # fixed mode
    encoding_profile: str = ""  # H.264/H.265 only; "" = Resolve's default
    resolution: str = "source"  # see RESOLUTION_MODES (aspect always kept)
    audio_codec: str = "auto"   # auto | aac | lpcm
    builtin: bool = False
    # v2 fields. All default to "behave exactly as before", so profiles saved
    # by an older app load unchanged.
    max_width: int = 0          # resolution == "custom" only; 0 = no limit
    max_height: int = 0
    audio_channel_mode: str = "same_as_source"   # see AUDIO_CHANNEL_MODES
    audio_bit_depth: int = 0    # PCM only; 0 = Resolve's default
    audio_sample_rate: int = 0  # 0 = Resolve's default
    filename_prefix: str = ""   # proxy = {prefix}{source stem}{suffix}{ext}
    filename_suffix: str = ""
    data_burn_in: str = ""      # "" = leave alone | "None" | "Same as project"
    color_space_tag: str = ""   # "" = leave alone, else a Resolve tag name
    gamma_tag: str = ""
    # v3 fields, defaults again = old behaviour.
    lut_mode: str = "none"      # see LUT_MODES
    lut_path: str = ""          # lut_mode == "custom" only
    scale_mode: str = "fit"     # see SCALE_MODES

    @property
    def applies_lut(self) -> bool:
        return self.lut_mode in ("sidecar", "custom")

    @property
    def is_emotion_studios(self) -> bool:
        return self.id == EMOTION_STUDIOS_PROFILE_ID

    @property
    def pads_to_box(self) -> bool:
        """True when scale_mode 'pad' actually changes the frame: a fit box
        with both dimensions (fit_1080p / fit_720p / custom W x H)."""
        if self.scale_mode != "pad":
            return False
        if self.resolution in FIT_BOXES:
            return True
        return self.resolution == "custom" and bool(self.max_width and self.max_height)

    @property
    def renames_output(self) -> bool:
        """True when proxies get a prefix/suffix (rendered via staging)."""
        return bool(self.filename_prefix or self.filename_suffix)

    @property
    def family(self) -> str:
        return codec_family(self.codec, self.codec_label)

    @property
    def container(self) -> _Container:
        c = _container_for(self.format)
        assert c is not None, self.format  # normalize_profile guarantees it
        return c

    def to_dict(self) -> dict:
        d = asdict(self)
        # Derived, output-only: lets the UI show the right controls offline.
        d["family"] = self.family
        d["extension"] = self.container.extension
        d["summary"] = describe(self)
        return d


def _clean_text(value, field_name: str, max_len: int, required: bool = True) -> str:
    text = re.sub(r"\s+", " ", str(value or ""))   # tabs/newlines become spaces
    text = _CONTROL_RE.sub("", text).strip()[:max_len].strip()
    if required and not text:
        raise ProfileError(f"Profile {field_name} is empty.")
    return text


def normalize_profile(data: dict, *, builtin: bool = False) -> OutputProfile:
    """Validate an untrusted profile dict (from the Swift app or the profiles
    file) and return an OutputProfile. Raises ProfileError with a message fit
    to show the user. Derived keys (family, extension, summary) are ignored."""
    if not isinstance(data, dict):
        raise ProfileError("Profile must be an object.")

    pid = str(data.get("id") or "").strip()
    if not pid:
        pid = f"user.{uuid.uuid4().hex[:8]}"
    if not _ID_RE.match(pid):
        raise ProfileError(f"Profile id {pid!r} has characters that aren't allowed.")
    if pid.startswith(BUILTIN_PREFIX) != builtin:
        raise ProfileError(
            f"Profile id {pid!r}: ids starting with '{BUILTIN_PREFIX}' are reserved "
            "for built-in profiles.")

    name = _clean_text(data.get("name"), "name", 60)

    fmt = str(data.get("format") or "").strip()
    if not _RESOLVE_TOKEN_RE.match(fmt):
        raise ProfileError(f"{name}: format is missing or invalid.")
    container = _container_for(fmt)
    if container is None:
        allowed = ", ".join(c.label for c in _CONTAINERS)
        raise ProfileError(
            f"{name}: {fmt!r} can't hold proxies. Use {allowed} "
            "(one file per clip, named after the source).")

    codec = str(data.get("codec") or "").strip()
    if not _RESOLVE_TOKEN_RE.match(codec):
        raise ProfileError(f"{name}: codec is missing or invalid.")
    codec_label = _clean_text(data.get("codec_label"), "codec label", 64, required=False)
    family = codec_family(codec, codec_label)

    mode = str(data.get("bitrate_mode") or "auto")
    if mode not in BITRATE_MODES and not (
            builtin and pid == EMOTION_STUDIOS_PROFILE_ID and mode == "source_height"):
        raise ProfileError(f"{name}: bitrate mode {mode!r} isn't one of {', '.join(BITRATE_MODES)}.")
    kbps = 0
    if mode == "fixed":
        try:
            kbps = int(data.get("bitrate_kbps") or 0)
        except (TypeError, ValueError):
            kbps = 0
        if not MIN_KBPS <= kbps <= MAX_KBPS:
            raise ProfileError(
                f"{name}: bitrate must be between {MIN_KBPS:,} and {MAX_KBPS:,} kbps.")

    enc = str(data.get("encoding_profile") or "")
    if enc:
        allowed_enc = ENCODING_PROFILES.get(family, ())
        if enc not in allowed_enc:
            raise ProfileError(
                f"{name}: encoding profile {enc!r} doesn't apply to this codec.")

    resolution = str(data.get("resolution") or "source")
    if resolution not in RESOLUTION_MODES:
        raise ProfileError(
            f"{name}: resolution must be one of {', '.join(RESOLUTION_MODES)}.")
    max_w = max_h = 0
    if resolution == "custom":
        max_w = _int_field(data, "max_width", name, "maximum width")
        max_h = _int_field(data, "max_height", name, "maximum height")
        for label, v in (("maximum width", max_w), ("maximum height", max_h)):
            if v and not (MIN_CUSTOM_DIM <= v <= MAX_CUSTOM_DIM and v % 2 == 0):
                raise ProfileError(
                    f"{name}: {label} must be an even number from "
                    f"{MIN_CUSTOM_DIM} to {MAX_CUSTOM_DIM} (or 0 for no limit).")
        if not max_w and not max_h:
            raise ProfileError(
                f"{name}: a custom size needs a maximum width or height.")

    audio = str(data.get("audio_codec") or "auto")
    if audio not in AUDIO_CODECS:
        raise ProfileError(f"{name}: audio must be auto, aac or lpcm.")
    if audio == "aac" and container.key == "mxf_op1a":
        raise ProfileError(f"{name}: MXF proxies need PCM audio, not AAC.")

    channel_mode = str(data.get("audio_channel_mode") or "same_as_source")
    if channel_mode not in AUDIO_CHANNEL_MODES:
        raise ProfileError(
            f"{name}: audio channels must be one of {', '.join(AUDIO_CHANNEL_MODES)}.")
    bit_depth = _int_field(data, "audio_bit_depth", name, "audio bit depth")
    if bit_depth not in AUDIO_BIT_DEPTHS:
        raise ProfileError(f"{name}: audio bit depth must be 16 or 24 (or 0 for default).")
    sample_rate = _int_field(data, "audio_sample_rate", name, "audio sample rate")
    if sample_rate not in AUDIO_SAMPLE_RATES:
        raise ProfileError(
            f"{name}: audio sample rate must be 44100 or 48000 (or 0 for default).")

    prefix = _affix(data.get("filename_prefix"), name, "prefix")
    suffix = _affix(data.get("filename_suffix"), name, "suffix")
    if prefix.startswith("."):
        raise ProfileError(f"{name}: a file name prefix can't start with '.' "
                           "(the proxies would be hidden).")
    if suffix.endswith("."):
        raise ProfileError(f"{name}: a file name suffix can't end with '.'.")

    burn_in = str(data.get("data_burn_in") or "").strip()
    if burn_in not in DATA_BURN_IN_VALUES:
        raise ProfileError(f"{name}: data burn-in must be None or Same as project.")
    color_tag = _resolve_tag(data.get("color_space_tag"), name, "color space tag")
    gamma_tag = _resolve_tag(data.get("gamma_tag"), name, "gamma tag")

    lut_mode = str(data.get("lut_mode") or "none")
    if lut_mode not in LUT_MODES:
        raise ProfileError(f"{name}: LUT must be one of {', '.join(LUT_MODES)}.")
    lut_path = _lut_path(data.get("lut_path"), name) if lut_mode == "custom" else ""

    scale_mode = str(data.get("scale_mode") or "fit")
    if scale_mode not in SCALE_MODES:
        raise ProfileError(f"{name}: scaling must be one of {', '.join(SCALE_MODES)}.")

    return OutputProfile(
        id=pid, name=name, format=fmt, codec=codec, codec_label=codec_label,
        bitrate_mode=mode, bitrate_kbps=kbps,
        encoding_profile=enc, resolution=resolution, audio_codec=audio,
        builtin=builtin,
        max_width=max_w, max_height=max_h,
        audio_channel_mode=channel_mode, audio_bit_depth=bit_depth,
        audio_sample_rate=sample_rate,
        filename_prefix=prefix, filename_suffix=suffix,
        data_burn_in=burn_in, color_space_tag=color_tag, gamma_tag=gamma_tag,
        lut_mode=lut_mode, lut_path=lut_path, scale_mode=scale_mode,
    )


def _lut_path(value, name: str) -> str:
    """A custom LUT file path: non-empty, a LUT extension, no control
    characters, at most MAX_LUT_PATH. Existence is checked at render time
    (the file may live on a drive that isn't mounted while editing)."""
    text = "" if value is None else str(value).strip()
    if not text:
        raise ProfileError(f"{name}: choose a LUT file for the custom LUT.")
    if _CONTROL_RE.search(text):
        raise ProfileError(f"{name}: the LUT path has characters that aren't allowed.")
    if len(text) > MAX_LUT_PATH:
        raise ProfileError(f"{name}: the LUT path is longer than {MAX_LUT_PATH} characters.")
    if not text.casefold().endswith(LUT_EXTENSIONS):
        raise ProfileError(
            f"{name}: the LUT must be a {', '.join(LUT_EXTENSIONS)} file.")
    return text


def _sidecar_lut_stem_matches(lut_stem: str, clip_stem: str) -> bool:
    """A LUT stem belongs to the clip when it is the clip stem itself, the
    stem plus a Sony-style 'L01' index, or the stem plus a separator
    ('_', '-', '.') and anything. 'C0010.cube' / 'C0010L01.cube' never
    belong to C001.MXF (both casefolded)."""
    if not lut_stem.startswith(clip_stem):
        return False
    rest = lut_stem[len(clip_stem):]
    return (rest == "" or re.fullmatch(r"l\d{1,3}", rest) is not None
            or rest[0] in ("_", "-", "."))


# Clip extensions (mirrors models.VIDEO_EXTENSIONS, which imports this
# module): another clip in the folder can own a separator-style LUT.
_SIDECAR_CLIP_EXTENSIONS = frozenset({
    ".mxf", ".mp4", ".mov", ".r3d", ".braw", ".ari",
    ".crm", ".rmf", ".dng", ".nev", ".insv",
})


def find_sidecar_lut(clip_path) -> Optional[Path]:
    """The camera's per-clip LUT beside a clip: a '{stem}*.cube' file in the
    clip's folder, matched case-insensitively (Sony Venice 2 writes
    A999C001_220101FHL01.cube next to A999C001_220101FH.mxf).

    Preference: the exact '{stem}.cube', then '{stem}L01.cube', then a
    separator match ('{stem}_…', '-', '.'). A separator match that belongs
    to a DIFFERENT clip in the same folder (A001C001.mov must not take
    A001C001_220101FHL01.cube while A001C001_220101FH.mxf sits beside it) is
    never used. Sorted by name within a tier so the choice is deterministic;
    None when there isn't one or the folder can't be read."""
    try:
        p = Path(clip_path)
        stem = p.stem.casefold()
        if not stem:
            return None
        entries = [e for e in p.parent.iterdir()
                   if not e.name.startswith(".") and e.is_file()]
    except OSError:
        return None
    other_clip_stems = {
        e.stem.casefold() for e in entries
        if e.suffix.casefold() in _SIDECAR_CLIP_EXTENSIONS
        and e.stem.casefold() != stem
    }
    tiers: Dict[int, List[Path]] = {0: [], 1: [], 2: []}
    for e in entries:
        if e.suffix.casefold() != ".cube":
            continue
        lut_stem = e.stem.casefold()
        if not _sidecar_lut_stem_matches(lut_stem, stem):
            continue
        rest = lut_stem[len(stem):]
        if rest == "":
            tiers[0].append(e)
        elif re.fullmatch(r"l\d{1,3}", rest):
            tiers[1].append(e)
        elif not any(len(o) > len(stem) and _sidecar_lut_stem_matches(lut_stem, o)
                     for o in other_clip_stems):
            tiers[2].append(e)
    for tier in (0, 1, 2):
        if tiers[tier]:
            return sorted(tiers[tier], key=lambda e: e.name.casefold())[0]
    return None


def _int_field(data: dict, key: str, name: str, label: str) -> int:
    """An optional integer field (missing/None/"" = 0). Booleans and
    non-integers are rejected rather than coerced."""
    value = data.get(key)
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise ProfileError(f"{name}: {label} must be a number.")
    if isinstance(value, float):
        if not value.is_integer():
            raise ProfileError(f"{name}: {label} must be a whole number.")
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise ProfileError(f"{name}: {label} must be a number.")


def _affix(value, name: str, which: str) -> str:
    """A file name prefix/suffix: [A-Za-z0-9._-], at most 32, no '..'."""
    text = "" if value is None else str(value)
    if not _AFFIX_RE.match(text) or ".." in text:
        raise ProfileError(
            f"{name}: the file name {which} may only use letters, digits, '.', '_' "
            "and '-' (up to 32, no '..').")
    return text


def _resolve_tag(value, name: str, label: str) -> str:
    """An optional Resolve setting token (color space / gamma tag name)."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if text and not _RESOLVE_TOKEN_RE.match(text):
        raise ProfileError(f"{name}: {label} {text!r} isn't a valid Resolve value.")
    return text


# Built-ins. Codec ids are the ones Resolve 21.2 reports (checked live on the
# Mac Studio, 2026-11-10); codec_label is the description it shows, so the
# tolerant matcher still finds the codec if a future Resolve renames the id.
# The first one reproduces the app's original hard-coded settings exactly.
_BUILTIN_SPECS = (
    dict(id="builtin.h264-auto", name="H.264 (auto bitrate)",
         format="mov", codec="H264", codec_label="H.264"),
    dict(id="builtin.h265-auto", name="H.265 (auto bitrate)",
         format="mov", codec="H265", codec_label="H.265"),
    dict(id="builtin.prores-proxy", name="ProRes 422 Proxy",
         format="mov", codec="ProRes422P", codec_label="Apple ProRes 422 Proxy"),
    dict(id="builtin.prores-lt", name="ProRes 422 LT",
         format="mov", codec="ProRes422LT", codec_label="Apple ProRes 422 LT"),
    # Practical production defaults: 1080p-fit proxies named {clip}_Proxy.
    dict(id="builtin.prores-proxy-1080p", name="ProRes 422 Proxy (1080p)",
         format="mov", codec="ProRes422P", codec_label="Apple ProRes 422 Proxy",
         resolution="fit_1080p", audio_codec="lpcm", audio_bit_depth=24,
         audio_sample_rate=48000, filename_suffix="_Proxy"),
    dict(id="builtin.h264-1080p-proxy", name="H.264 1080p (_Proxy)",
         format="mov", codec="H264", codec_label="H.264",
         resolution="fit_1080p", filename_suffix="_Proxy"),
    dict(id=EMOTION_STUDIOS_PROFILE_ID, name="Emotion Studios",
         format="mov", codec="H265", codec_label="H.265",
         bitrate_mode="source_height", resolution="source",
         audio_channel_mode="same_as_source"),
)

BUILTIN_PROFILES: Tuple[OutputProfile, ...] = tuple(
    normalize_profile(s, builtin=True) for s in _BUILTIN_SPECS)
_BUILTIN_BY_ID = {p.id: p for p in BUILTIN_PROFILES}


def default_profile() -> OutputProfile:
    return _BUILTIN_BY_ID[DEFAULT_PROFILE_ID]


def profile_from_param(value: Union[None, str, dict],
                       path: Optional[Path] = None) -> OutputProfile:
    """Turn a bridge `output_profile` param into a profile.

    None -> the default (the app's original H.264 behaviour). A string is an id
    looked up among built-ins and saved profiles. A dict is a full profile; a
    built-in id always resolves to the built-in definition so a caller can't
    redefine one."""
    if value is None or value == "":
        return default_profile()
    if isinstance(value, str):
        if value in _BUILTIN_BY_ID:
            return _BUILTIN_BY_ID[value]
        for p in _load_user_profiles(path)[0]:
            if p.id == value:
                return p
        raise ProfileError(f"No output profile with id {value!r}.")
    if isinstance(value, dict):
        pid = str(value.get("id") or "")
        if pid in _BUILTIN_BY_ID:
            return _BUILTIN_BY_ID[pid]
        return normalize_profile(value)
    raise ProfileError("output_profile must be an id or an object.")


def with_fixed_bitrate(profile: OutputProfile, kbps: int) -> OutputProfile:
    """Legacy `bitrate=` callers: a positive bitrate overrides an auto profile."""
    if kbps > 0 and profile.bitrate_mode == "auto":
        return replace(profile, bitrate_mode="fixed", bitrate_kbps=int(kbps))
    return profile


# ---------------------------------------------------------------------------
# Derived settings
# ---------------------------------------------------------------------------

def auto_bitrate_kbps(width: int, height: int, fps: float) -> int:
    """The original auto ladder: by frame size and frame rate."""
    pixels = (width or 0) * (height or 0)
    fps = fps or 0
    if pixels <= 3840 * 2160 and fps <= 30:
        return 8000
    if pixels <= 3840 * 2160 and fps <= 60:
        return 16000
    if pixels > 3840 * 2160 and fps <= 30:
        return 12000
    return 20000


def _even(v: float) -> int:
    return max(2, int(round(v / 2.0)) * 2)


def _fit_box(profile: OutputProfile) -> Tuple[Optional[int], Optional[int]]:
    """(max width, max height) for fit/custom modes; None = no limit."""
    if profile.resolution in FIT_BOXES:
        return FIT_BOXES[profile.resolution]
    return (profile.max_width or None, profile.max_height or None)


def output_dimensions(profile: OutputProfile, width: int, height: int) -> Tuple[int, int]:
    """Output frame size. Scaling keeps the aspect ratio and even dimensions,
    which Premiere needs to attach a smaller proxy to its original.

    source: unchanged. half/quarter: divided, rounded to even. fit_1080p /
    fit_720p / custom: scaled DOWN to fit the box (never up: a source already
    inside the box is left as it is), rounded to even, never below 2.
    scale_mode 'pad' with a W x H box: exactly the box (the picture is fit
    inside it with bars), unless the source already fits inside it."""
    w, h = int(width or 0), int(height or 0)
    if not w or not h or profile.resolution == "source":
        return w, h
    if profile.resolution in RESOLUTIONS:
        div = RESOLUTIONS[profile.resolution]
        return _even(w / div), _even(h / div)
    box_w, box_h = _fit_box(profile)
    if profile.pads_to_box:
        # Exact box frame (letterboxed/pillarboxed by Resolve's scale-to-fit).
        # A preset box (fit_1080p / fit_720p) turns portrait for portrait
        # footage, so a vertical phone clip isn't a thin strip in a landscape
        # frame; an explicit custom W x H is kept as the user typed it.
        if profile.resolution in FIT_BOXES and h > w and box_w > box_h:
            box_w, box_h = box_h, box_w
        # A source already inside the box with the box's aspect keeps its own
        # size (never upscaled); a smaller source of another aspect is padded.
        if w <= box_w and h <= box_h and abs(w / h - box_w / box_h) <= 0.01:
            return w, h
        return box_w, box_h
    scale = min(box_w / w if box_w else 1.0, box_h / h if box_h else 1.0, 1.0)
    if scale >= 1.0:
        return w, h
    out_w, out_h = _even(w * scale), _even(h * scale)
    # Rounding to even can't push past an even box edge, but clamp anyway.
    if box_w:
        out_w = min(out_w, box_w)
    if box_h:
        out_h = min(out_h, box_h)
    return out_w, out_h


def preview_dimensions(profile: OutputProfile, sample_w: int = 4096,
                       sample_h: int = 2160) -> Tuple[int, int]:
    """What a sample source size becomes, for the profile editor's preview."""
    return output_dimensions(profile, sample_w, sample_h)


def expected_proxy_stem(profile: Optional[OutputProfile], source_stem: str) -> str:
    """The proxy file stem this profile writes for a source stem:
    '{prefix}{stem}{suffix}' (just the stem when neither is set)."""
    if profile is None:
        return source_stem
    return f"{profile.filename_prefix}{source_stem}{profile.filename_suffix}"


def video_quality_value(profile: OutputProfile, family: str,
                        out_w: int, out_h: int, fps: float) -> Optional[int]:
    """Resolve's VideoQuality for this job, or None to leave it alone.

    Fixed-rate codecs (ProRes/DNx) never get one: the flavour sets the rate."""
    takes_rate = family in LONG_GOP_FAMILIES or family == "other"
    if not takes_rate:
        return None
    if profile.bitrate_mode == "source_height":
        for max_height, kbps in ((1500, 4000), (2500, 8000), (3500, 10000)):
            if out_h <= max_height:
                return kbps
        return 16000
    if profile.bitrate_mode == "fixed":
        return profile.bitrate_kbps
    if family in LONG_GOP_FAMILIES:
        return auto_bitrate_kbps(out_w, out_h, fps)
    return None  # unknown codec on auto: Resolve's own default


def audio_codec_value(profile: OutputProfile, family: str) -> Optional[str]:
    """Resolve's AudioCodec, or None to keep Resolve's default for the codec
    (PCM for ProRes/DNx/MXF). Auto = AAC alongside H.264/H.265 in MOV/MP4,
    which is what the app always did."""
    if profile.audio_codec in ("aac", "lpcm"):
        return profile.audio_codec
    if family in LONG_GOP_FAMILIES and profile.container.key in ("mov", "mp4"):
        return "aac"
    return None


def audio_is_pcm(profile: OutputProfile, family: str) -> bool:
    """True when the proxy's audio is PCM (chosen, or Resolve's default for
    the codec), i.e. bit depth applies."""
    return audio_codec_value(profile, family) != "aac"


def build_audio_mapping(mode: str, embedded_channels: int) -> Optional[dict]:
    """The MediaPoolItem.SetAudioMapping() payload for an audio channel mode,
    or None to leave the clip's mapping alone.

    mono_tracks: channel i -> its own mono track i (1..N), so Premiere sees
    discrete channels. ch1_2_mono: channels 1 and 2 only, each its own mono
    track (one track for a mono source). stereo: one stereo track from ch 1-2
    (ch 1 twice for a mono source). Anything else, or a clip with no audio:
    None."""
    try:
        n = int(embedded_channels or 0)
    except (TypeError, ValueError):
        n = 0
    if n <= 0:
        return None
    if mode == "mono_tracks":
        return {"track_mapping": {
            str(i): {"channel_idx": [i], "mute": False, "type": "mono"}
            for i in range(1, n + 1)}}
    if mode == "ch1_2_mono":
        return {"track_mapping": {
            str(i): {"channel_idx": [i], "mute": False, "type": "mono"}
            for i in range(1, min(n, 2) + 1)}}
    if mode == "stereo":
        return {"track_mapping": {
            "1": {"channel_idx": [1, 2] if n >= 2 else [1, 1],
                  "mute": False, "type": "stereo"}}}
    return None


def _raster_text(profile: OutputProfile) -> str:
    fixed = {"source": "source size", "half": "half size", "quarter": "quarter size",
             "fit_1080p": "fit 1080p", "fit_720p": "fit 720p"}
    if profile.resolution in fixed:
        text = fixed[profile.resolution]
        if profile.pads_to_box:
            text = text.replace("fit ", "pad ")
        return text
    w, h = profile.max_width, profile.max_height
    if w and h:
        return f"{'pad' if profile.pads_to_box else 'fit'} {w}x{h}"
    return f"max {w} wide" if w else f"max {h} high"


def describe(profile: OutputProfile, format_label: str = "", codec_label: str = "") -> str:
    """One line for the UI and logs: 'QuickTime · H.264 · auto bitrate · source size · AAC'.
    Audio depth/rate/channel layout and file naming appear only when set."""
    parts = [format_label or profile.container.label,
             codec_label or profile.codec_label or profile.codec]
    fam = profile.family
    if fam in LONG_GOP_FAMILIES or fam == "other":
        if profile.bitrate_mode == "fixed":
            parts.append(f"{profile.bitrate_kbps / 1000:g} Mbps")
        elif profile.bitrate_mode == "source_height":
            parts.append("4–16 Mbps by source height")
        elif fam in LONG_GOP_FAMILIES:
            parts.append("auto bitrate")
    if profile.encoding_profile:
        parts.append(profile.encoding_profile)
    parts.append(_raster_text(profile))
    if profile.audio_channel_mode == "none":
        parts.append("no audio")
    else:
        audio = audio_codec_value(profile, fam)
        text = {"aac": "AAC", "lpcm": "PCM", None: "PCM"}[audio]
        if audio != "aac" and profile.audio_bit_depth:
            text += f" {profile.audio_bit_depth}-bit"
        if profile.audio_sample_rate:
            text += f" {profile.audio_sample_rate / 1000:g} kHz"
        parts.append(text)
        if profile.audio_channel_mode == "mono_tracks":
            parts.append("mono tracks")
        elif profile.audio_channel_mode == "ch1_2_mono":
            parts.append("ch 1-2 mono")
        elif profile.audio_channel_mode == "stereo":
            parts.append("stereo")
    if profile.lut_mode == "sidecar":
        parts.append("Sidecar LUT")
    elif profile.lut_mode == "custom":
        parts.append(f"LUT: {os.path.basename(profile.lut_path) or profile.lut_path}")
    if profile.renames_output:
        parts.append(f"{profile.filename_prefix}<clip>{profile.filename_suffix}")
    return " · ".join(parts)


# ---------------------------------------------------------------------------
# Matching against what this Resolve offers
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ResolvedProfile:
    """A profile bound to the exact ids this Resolve accepts."""
    profile: OutputProfile
    format_id: str
    format_label: str
    codec_id: str
    codec_label: str
    extension: str
    family: str
    verified: bool      # False = Resolve couldn't be asked; ids are the profile's own

    @property
    def summary(self) -> str:
        return describe(self.profile, self.format_label, self.codec_label)

    def check_dict(self, status: str = "ok", message: Optional[str] = None) -> dict:
        return {
            "status": status,
            "message": message,
            "profile_id": self.profile.id,
            "profile_name": self.profile.name,
            "format_label": self.format_label,
            "codec_label": self.codec_label,
            "extension": self.extension,
            "summary": self.summary,
        }


def static_resolution(profile: OutputProfile) -> ResolvedProfile:
    """Bind a profile without asking Resolve (estimates, offline use)."""
    c = profile.container
    return ResolvedProfile(
        profile=profile, format_id=profile.format, format_label=c.label,
        codec_id=profile.codec, codec_label=profile.codec_label or profile.codec,
        extension=c.extension, family=profile.family, verified=False,
    )


def _as_dict(value) -> Dict[str, str]:
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items()}
    return {}


def resolve_against(profile: OutputProfile, formats: Dict[str, str],
                    get_codecs: Callable[[str], Dict[str, str]]) -> ResolvedProfile:
    """Bind a profile to this Resolve's format/codec ids.

    `formats` is GetRenderFormats() ({label: id}); `get_codecs(format_id)` is
    GetRenderCodecs ({description: id}). Raises ProfileUnverifiable when Resolve
    reports nothing, ProfileError when it lacks the format or codec."""
    formats = _as_dict(formats)
    if not formats:
        raise ProfileUnverifiable("Resolve didn't report its render formats.")

    want = profile.container
    fmt_hit: Optional[Tuple[str, str]] = None
    for label, fid in formats.items():
        if _container_for(fid, label) is want:
            exact = _norm(fid) == _norm(profile.format)
            if fmt_hit is None or exact:
                fmt_hit = (label, fid)
            if exact:
                break
    if fmt_hit is None:
        raise ProfileError(
            f"{profile.name}: this Resolve can't render {want.label} files.")
    fmt_label, fmt_id = fmt_hit

    codecs = _as_dict(get_codecs(fmt_id))
    if not codecs:
        raise ProfileUnverifiable(f"Resolve didn't report codecs for {fmt_label}.")

    wanted = {_norm(profile.codec), _norm(profile.codec_label)} - {""}
    best: Optional[Tuple[int, str, str]] = None   # (rank, desc, id); lower rank wins
    for desc, cid in codecs.items():
        if cid == profile.codec:
            rank = 0
        elif _norm(cid) in wanted:
            rank = 1
        elif _norm(desc) in wanted:
            rank = 2
        else:
            continue
        if best is None or rank < best[0]:
            best = (rank, desc, cid)
    if best is None:
        offered = ", ".join(sorted(codecs.keys(), key=str.casefold))
        raise ProfileError(
            f"{profile.name}: this Resolve doesn't offer "
            f"{profile.codec_label or profile.codec} in {fmt_label}. "
            f"It offers: {offered}.")
    _, codec_desc, codec_id = best

    return ResolvedProfile(
        profile=profile, format_id=fmt_id, format_label=fmt_label,
        codec_id=codec_id, codec_label=codec_desc,
        extension=want.extension, family=codec_family(codec_id, codec_desc),
        verified=True,
    )


def resolve_for_project(project, profile: OutputProfile) -> ResolvedProfile:
    """resolve_against() using a live Resolve project's getters."""
    try:
        formats = project.GetRenderFormats()
    except Exception as e:  # Resolve scripting raises odd things when busy
        raise ProfileUnverifiable(f"Couldn't read render formats from Resolve: {e}")

    def get_codecs(fid):
        try:
            return project.GetRenderCodecs(fid)
        except Exception as e:
            raise ProfileUnverifiable(f"Couldn't read codecs from Resolve: {e}")

    return resolve_against(profile, formats, get_codecs)


def check_profile(project, profile: OutputProfile) -> dict:
    """Preflight check as a JSON-ready dict: status ok | unverified | error."""
    if project is None:
        r = static_resolution(profile)
        return r.check_dict("unverified",
                            "Couldn't reach a Resolve project to confirm the codec. "
                            "It will be checked when the render starts.")
    try:
        return resolve_for_project(project, profile).check_dict("ok")
    except ProfileUnverifiable as e:
        return static_resolution(profile).check_dict(
            "unverified", f"{e} The codec will be checked when the render starts.")
    except ProfileError as e:
        return static_resolution(profile).check_dict("error", str(e))


def list_render_options(formats: Dict[str, str],
                        get_codecs: Callable[[str], Dict[str, str]]) -> List[dict]:
    """The formats a proxy may use, with the codecs this Resolve offers for
    each, for the profile editor's pickers."""
    out = []
    for label, fid in _as_dict(formats).items():
        c = _container_for(fid, label)
        if c is None:
            continue
        try:
            codecs = _as_dict(get_codecs(fid))
        except Exception as e:
            log.warning("GetRenderCodecs(%r) failed: %s", fid, e)
            codecs = {}
        out.append({
            "id": fid,
            "label": label,
            "extension": c.extension,
            "codecs": sorted(
                ({"id": cid, "label": desc, "family": codec_family(cid, desc),
                  "long_gop": codec_family(cid, desc) in LONG_GOP_FAMILIES}
                 for desc, cid in codecs.items()),
                key=lambda d: d["label"].casefold()),
        })
    out.sort(key=lambda d: [c.key for c in _CONTAINERS].index(
        _container_for(d["id"], d["label"]).key))
    return out


# ---------------------------------------------------------------------------
# Applying a profile to a Resolve render job
# ---------------------------------------------------------------------------

def apply_to_project(project, resolved: ResolvedProfile, *, width: int, height: int,
                     fps: float, target_dir: str,
                     source_has_audio: bool = True) -> Tuple[Optional[str], List[str]]:
    """Set format, codec and render settings for one job.

    Returns (error, warnings). An error means the job must NOT be queued:
    Resolve didn't take the format/codec, so it would render something else.
    Warnings are settings Resolve refused (audio codec, encoding profile,
    bitrate); the job still renders, and post-render verification still
    counts the output files in target_dir.
    Call after loading the base preset, which resets these settings."""
    profile = resolved.profile
    warnings: List[str] = []

    set_ok = bool(project.SetCurrentRenderFormatAndCodec(resolved.format_id, resolved.codec_id))
    try:
        current = project.GetCurrentRenderFormatAndCodec()
    except Exception:
        current = None
    took = None
    if isinstance(current, dict) and current.get("format") and current.get("codec"):
        took = (_norm(current["format"]) in {_norm(resolved.format_id), _norm(resolved.format_label)}
                and _norm(current["codec"]) in {_norm(resolved.codec_id), _norm(resolved.codec_label)})
    if took is False or (took is None and not set_ok):
        got = ""
        if isinstance(current, dict):
            got = f" (it's set to {current.get('format')} / {current.get('codec')})"
        return (f"Resolve didn't accept {resolved.format_label} / {resolved.codec_label}"
                f"{got}. Nothing was queued for this timeline."), warnings

    out_w, out_h = output_dimensions(profile, width, height)
    export_audio = profile.audio_channel_mode != "none" and source_has_audio
    # TargetDir goes in its own call and a refusal is FATAL (M9): a job
    # queued with Resolve's previous TargetDir would render into some other
    # folder, where verification never finds it (or, worse, over files there).
    if not project.SetRenderSettings({"TargetDir": target_dir}):
        return (f"Resolve refused the output folder {target_dir}. Nothing was "
                "queued for this timeline."), warnings
    settings = {
        "SelectAllFrames": True,
        "ExportVideo": True,
        "ExportAudio": export_audio,
        "FormatWidth": out_w,
        "FormatHeight": out_h,
        # MUST stay False: per-card proxy dirs prevent cross-card overwrite, and
        # a uniquified name would break the exact-stem post-render check.
        "UseUniqueFilenames": False,
    }
    # Only a known rate is sent: FrameRate 0 / None is refused by Resolve and
    # would fail the whole settings call (M9).
    try:
        if fps and float(fps) > 0:
            settings["FrameRate"] = fps
    except (TypeError, ValueError):
        pass
    if profile.container.network_optimization:
        settings["NetworkOptimization"] = True
    if not project.SetRenderSettings(settings):
        warnings.append("Resolve reported a problem applying the render settings; "
                        "check the output folder and frame size of this timeline.")

    # The rest go one call each, so one refused value can't drop the others
    # (and a key an older Resolve doesn't know can't fail TargetDir/size).
    if profile.resolution != "source":
        # A loaded preset that renders at source resolution would ignore the
        # target size.
        if not project.SetRenderSettings({"RenderAtSourceResolution": False}):
            warnings.append("Resolve refused turning off Render at Source "
                            "Resolution; check this proxy's frame size.")
    if profile.pads_to_box:
        # Sizing/blanking must apply to the output so the picture is fit
        # inside the exact box (Resolve 21.2 render settings keys).
        if not project.SetRenderSettings({"DisableSizingAndBlankingOutput": False}):
            warnings.append("Resolve refused applying sizing to the output; the "
                            "letterbox/pillarbox padding may be missing.")
    if export_audio:
        audio = audio_codec_value(profile, resolved.family)
        if audio and not project.SetRenderSettings({"AudioCodec": audio}):
            warnings.append(f"Resolve refused audio codec {audio}; it used its default.")
        if profile.audio_bit_depth and audio_is_pcm(profile, resolved.family):
            if not project.SetRenderSettings({"AudioBitDepth": profile.audio_bit_depth}):
                warnings.append(f"Resolve refused {profile.audio_bit_depth}-bit audio; "
                                "it used its default bit depth.")
        if profile.audio_sample_rate:
            if not project.SetRenderSettings({"AudioSampleRate": profile.audio_sample_rate}):
                warnings.append(f"Resolve refused a {profile.audio_sample_rate} Hz audio "
                                "sample rate; it used its default.")

    if profile.encoding_profile and resolved.family in LONG_GOP_FAMILIES:
        if not project.SetRenderSettings({"EncodingProfile": profile.encoding_profile}):
            warnings.append(f"Resolve refused encoding profile {profile.encoding_profile}.")

    for key, value, label in (("DataBurnIn", profile.data_burn_in, "data burn-in"),
                              ("ColorSpaceTag", profile.color_space_tag, "color space tag"),
                              ("GammaTag", profile.gamma_tag, "gamma tag")):
        if value and not project.SetRenderSettings({key: value}):
            warnings.append(f"Resolve refused {label} {value!r}; it kept its own setting.")

    # Bitrate last, so nothing above (or the preset) overrides it.
    vq = video_quality_value(profile, resolved.family, out_w, out_h, fps)
    if vq is not None and not project.SetRenderSettings({"VideoQuality": vq}):
        if profile.is_emotion_studios:
            return (f"Resolve refused the Emotion Studios target of {vq / 1000:g} Mbps "
                    f"for {out_w}×{out_h}. Nothing was queued for this timeline."), warnings
        warnings.append(f"Resolve refused video quality {vq}; it used its default.")

    return None, warnings


# ---------------------------------------------------------------------------
# Size estimate
# ---------------------------------------------------------------------------

# Published data rates in Mbps at 1920x1080, 29.97 fps (Apple ProRes white
# paper; Avid DNxHR specs). Scaled by pixel count and frame rate.
_INTRA_MBPS_1080P30 = (
    # (family, flavour tokens checked in order, Mbps)
    ("prores", "4444xq", 500), ("prores", "4444", 330), ("prores", "proxy", 45),
    ("prores", "lt", 102), ("prores", "hq", 220), ("prores", "", 147),
    ("dnxhr", "444", 440), ("dnxhr", "hqx", 220), ("dnxhr", "hq", 220),
    ("dnxhr", "sq", 145), ("dnxhr", "lb", 45), ("dnxhr", "", 145),
    ("dnxhd", "", 145),
)
_AAC_KBPS_PER_CH = 256
_PCM_KBPS_PER_CH = 48 * 24        # 48 kHz x 24-bit
_FALLBACK_CHANNELS = 4             # conservative when Resolve gave no channel count


def video_kbps_estimate(resolved: ResolvedProfile, out_w: int, out_h: int, fps: float) -> float:
    fam = resolved.family
    if fam in ("prores", "dnxhr", "dnxhd"):
        flavour = _norm(f"{resolved.codec_id} {resolved.codec_label}")
        for f, token, mbps in _INTRA_MBPS_1080P30:
            if f == fam and token in flavour:
                scale = (out_w * out_h) / (1920 * 1080) * (fps / 29.97)
                return mbps * 1000 * scale
    vq = video_quality_value(resolved.profile, fam, out_w, out_h, fps)
    if vq is not None:
        return float(vq)
    return float(auto_bitrate_kbps(out_w, out_h, fps))  # unknown codec on auto: ladder


def estimate_output_gb(profile: OutputProfile, clips: Sequence,
                       resolved: Optional[ResolvedProfile] = None) -> float:
    """Estimated total proxy size in GB for these clips (MediaClip-like:
    duration_sec, width, height, fps, audio_channels)."""
    resolved = resolved or static_resolution(profile)
    audio = audio_codec_value(profile, resolved.family)
    if profile.audio_channel_mode == "none":
        per_ch = 0.0
    elif audio == "aac":
        per_ch = float(_AAC_KBPS_PER_CH)
    elif profile.audio_bit_depth or profile.audio_sample_rate:
        rate_khz = (profile.audio_sample_rate or 48000) / 1000.0
        per_ch = rate_khz * (profile.audio_bit_depth or 24)
    else:
        per_ch = float(_PCM_KBPS_PER_CH)
    total_bits = 0.0
    for c in clips:
        dur = getattr(c, "duration_sec", None) or 0
        if dur <= 0:
            continue
        w = getattr(c, "width", None) or 1920
        h = getattr(c, "height", None) or 1080
        fps = getattr(c, "fps", None) or 29.97
        ch = getattr(c, "audio_channels", None) or _FALLBACK_CHANNELS
        if profile.audio_channel_mode == "stereo":
            ch = 2
        elif profile.audio_channel_mode == "ch1_2_mono":
            ch = min(ch, 2)
        out_w, out_h = output_dimensions(profile, w, h)
        kbps = video_kbps_estimate(resolved, out_w, out_h, fps) + per_ch * ch
        total_bits += kbps * 1000 * dur
    return total_bits / 8 / (1024 ** 3)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def profiles_path() -> Path:
    """User profiles file. A plain JSON file so the same set can be copied to
    another machine. PROXY_TRANSCODER_PROFILES overrides it (tests)."""
    override = os.environ.get("PROXY_TRANSCODER_PROFILES")
    if override:
        return Path(override)
    return Path.home() / "Library" / "Application Support" / "ProxyTranscoder" / "output_profiles.json"


def _load_user_profiles(path: Optional[Path] = None) -> Tuple[List[OutputProfile], str, List[str]]:
    """(user profiles, selected id, warnings). Never raises: a bad file or a bad
    entry is reported and skipped, and the built-ins still work."""
    path = path or profiles_path()
    warnings: List[str] = []
    if not path.exists():
        return [], DEFAULT_PROFILE_ID, warnings
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [], DEFAULT_PROFILE_ID, [f"Couldn't read {path.name}: {e}"]
    if not isinstance(data, dict):
        return [], DEFAULT_PROFILE_ID, [f"{path.name} isn't a profiles file."]

    profiles: List[OutputProfile] = []
    seen = set(_BUILTIN_BY_ID)
    raw_profiles = data.get("profiles") or []
    if not isinstance(raw_profiles, list):
        # L6: {"profiles": {...}} or a string would crash iteration.
        warnings.append(f"{path.name} has no profile list; saved profiles were skipped.")
        raw_profiles = []
    for raw in raw_profiles:
        try:
            p = normalize_profile(raw)
        except ProfileError as e:
            warnings.append(f"Skipped a saved profile: {e}")
            continue
        if p.id in seen:
            warnings.append(f"Skipped a saved profile with a duplicate id ({p.id}).")
            continue
        seen.add(p.id)
        profiles.append(p)

    selected = str(data.get("selected_id") or DEFAULT_PROFILE_ID)
    if selected not in seen or selected == EMOTION_STUDIOS_PROFILE_ID:
        selected = DEFAULT_PROFILE_ID
    return profiles, selected, warnings


def _listing(user: List[OutputProfile], selected: str, path: Path,
             warnings: List[str]) -> dict:
    return {
        "profiles": [p.to_dict() for p in BUILTIN_PROFILES] + [p.to_dict() for p in user],
        "selected_id": selected,
        "default_id": DEFAULT_PROFILE_ID,
        "path": str(path),
        "warnings": warnings,
    }


def load_profiles(path: Optional[Path] = None) -> dict:
    """Built-ins + saved profiles + the saved selection, JSON-ready."""
    path = path or profiles_path()
    user, selected, warnings = _load_user_profiles(path)
    return _listing(user, selected, path, warnings)


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_profiles(user_profiles: Sequence[dict], selected_id: Optional[str] = None,
                  path: Optional[Path] = None) -> dict:
    """Validate and save the user's profiles (built-ins are never written).

    All-or-nothing: one invalid profile raises ProfileError and nothing is
    written. An unreadable existing file is moved aside rather than lost."""
    path = path or profiles_path()
    profiles: List[OutputProfile] = []
    seen = set(_BUILTIN_BY_ID)
    for raw in user_profiles or []:
        if isinstance(raw, dict) and str(raw.get("id") or "") in _BUILTIN_BY_ID:
            continue  # the app may echo built-ins back; they aren't saved
        p = normalize_profile(raw)
        if p.id in seen:
            raise ProfileError(f"Two profiles share the id {p.id}.")
        seen.add(p.id)
        profiles.append(p)

    selected = (selected_id if selected_id in seen and selected_id != EMOTION_STUDIOS_PROFILE_ID
                else DEFAULT_PROFILE_ID)

    if path.exists():
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            aside = path.with_name(
                f"{path.name}.unreadable-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
            try:
                os.replace(path, aside)
                log.warning("Moved unreadable profiles file aside: %s", aside)
            except OSError as e:
                log.warning("Couldn't move unreadable profiles file aside: %s", e)

    payload = {
        "version": PROFILES_FILE_VERSION,
        "selected_id": selected,
        "profiles": [
            {k: v for k, v in asdict(p).items() if k != "builtin"} for p in profiles
        ],
    }
    _atomic_write_json(path, payload)
    return _listing(profiles, selected, path, [])
