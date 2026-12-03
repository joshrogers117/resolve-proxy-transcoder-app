"""
Camera Detection — Evidence-Fusion Architecture
================================================
Per-brand detector modules that collect evidence from multiple sources,
rank candidates, and report confidence levels.

Each detector handles one camera ecosystem and knows how to:
- Identify files that belong to its ecosystem
- Collect evidence from extensions, path structure, sidecars, and file headers
- Rank candidate models from strongest to weakest
- Provide a fallback label when specific model is unknown

Evidence flows through two passes:
1. Scan-time: extensions, path structure, sidecars, file headers
2. Preflight-time: Resolve metadata (added via add_resolve_evidence())
"""

import os
import re
import struct
import logging
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional, List, Tuple, Dict
from abc import ABC, abstractmethod

log = logging.getLogger("proxy-transcode")


# ============================================================================
# DATA STRUCTURES
# ============================================================================

@dataclass
class DetectionEvidence:
    """A single piece of evidence for camera classification."""
    method: str          # "extension", "path_structure", "naming_pattern", "sidecar",
                         # "resolve_metadata", "header_bytes", "folder_marker"
    source: str          # What was matched: ".r3d", "ALE:Camera_model=ALEXA Mini", etc.
    confidence: str      # "definitive", "strong", "inferred"
    camera_type: str     # Brand/ecosystem: "RED", "Canon_MXF", "ARRI", etc.
    camera_label: Optional[str] = None  # Specific model if known: "V-Raptor", "C300Mk3"


@dataclass
class CameraDetectionResult:
    """Complete result of classifying a media file."""
    camera_type: str                    # Final resolved ecosystem type
    camera_label: str                   # Final resolved model label
    confidence: str                     # "definitive", "strong", "inferred", "unresolved", "conflicting"
    evidence: List[DetectionEvidence] = field(default_factory=list)
    candidates: List[Tuple[str, str]] = field(default_factory=list)  # [(camera_type, camera_label), ...]
    conflict_reason: Optional[str] = None
    media_kind: str = "video"           # "video", "audio", "photo"

    def add_evidence(self, ev: DetectionEvidence):
        """Append evidence to this detection result."""
        self.evidence.append(ev)


# ============================================================================
# DETECTOR BASE CLASS
# ============================================================================

class BaseDetector(ABC):
    """Base class for camera brand detectors."""

    @abstractmethod
    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        """
        Collect all evidence this detector can find for the given file.

        Args:
            file_path: Absolute path to the media file
            context: Shared context dict with cached data (ALE, MIF, BMD MOV caches)

        Returns:
            List of DetectionEvidence items (may be empty)
        """
        ...

    def add_resolve_evidence(
        self, camera_str: str, cam_type: str, result: CameraDetectionResult
    ) -> bool:
        """
        Add Resolve metadata evidence to an existing detection result.
        Returns True if the evidence improved the result.
        """
        return False

    def _apply_resolve_model_evidence(
        self,
        camera_str: str,
        result: CameraDetectionResult,
        ecosystem: str,
        model_map: dict,
        generic_labels: tuple,
    ) -> bool:
        """Shared Resolve second-pass logic for all detectors.

        - Iterates ``model_map`` LONGEST-FIRST (finding #9) so a shorter
          keyword can't shadow a longer model (e.g. 'ILME-FX3' vs 'ILME-FX30').
        - On a model-map hit, only OVERWRITES the existing label when the
          existing label is a generic ecosystem token OR the new label is at
          least as specific — never downgrades a specific scan-time model
          (finding #0).
        - Falls back to the raw Resolve string only when it is NOT junk / a unit
          designation (finding #16) and the existing label is still generic.
        Returns True if any evidence was attached (improving or not).
        """
        name_upper = camera_str.upper()
        # Normalize separators so a non-standard spelling ("EOS R5  C",
        # "EOS R5-C") can't collapse a longer model key (R5C) onto a shorter
        # substring (R5) — same defect class as the header matcher (finding #27).
        name_norm = re.sub(r'[\s \-]+', ' ', name_upper)
        for keyword, label in _sorted_model_map(model_map):
            ku = keyword.upper()
            if _model_key_in(ku, name_upper) or _model_key_in(ku, name_norm):
                ev = DetectionEvidence(
                    method="resolve_metadata",
                    source=f"Camera Type={camera_str}",
                    confidence="strong",
                    camera_type=ecosystem,
                    camera_label=label,
                )
                result.add_evidence(ev)
                existing = result.camera_label
                if (not existing) or (existing in generic_labels) or \
                        _label_is_at_least_as_specific(label, existing):
                    result.camera_label = label
                    if result.confidence != "definitive":
                        result.confidence = "strong"
                return True

        # Raw-string fallback: only when it looks like a real model AND we are
        # still holding a generic ecosystem label (never overwrite a specific
        # scan-time model with a raw Resolve string).
        raw = camera_str.strip()
        if raw and not _is_junk_camera_string(raw) and \
                (not result.camera_label or result.camera_label in generic_labels):
            ev = DetectionEvidence(
                method="resolve_metadata",
                source=f"Camera Type={camera_str}",
                confidence="inferred",
                camera_type=ecosystem,
                camera_label=raw,
            )
            result.add_evidence(ev)
            result.camera_label = raw
            return True
        return False


# ============================================================================
# SHARED PATTERNS
# ============================================================================

# Clip filename → card ID pattern
# Matches: A001C001..., B005C009..., C005C001..., A_0003C059...
CLIP_CARD_PATTERN = re.compile(r'^([A-Z]_?\d{3,4})C\d{3,4}', re.IGNORECASE)

# RED clip filename → card ID pattern
# RED uses underscore separator: A001_C001_0101AB.R3D
RED_CLIP_PATTERN = re.compile(r'^([A-Z]\d{3,4})_C\d{3,4}', re.IGNORECASE)

# Canon card folder prefix pattern: "Canon" + card ID (with optional underscore)
CANON_CARD_PATTERN = re.compile(r'^Canon([A-Z]_?\d{3,4})$', re.IGNORECASE)

# Photo extensions
PHOTO_EXTENSIONS = {
    '.jpg', '.jpeg', '.heif', '.heic', '.dng',
    '.cr2', '.cr3', '.arw', '.nef', '.raf', '.orf',
    # .png and .tiff excluded — design/export formats, not camera output.
    # Including them causes false positives on project folders (Exports/, etc.)
}

# Audio extensions
AUDIO_EXTENSIONS = {'.wav', '.bwf', '.aif', '.aiff', '.mp3'}

# Confidence hierarchy for comparison
_CONFIDENCE_RANK = {
    "definitive": 3,
    "strong": 2,
    "inferred": 1,
    "unresolved": 0,
}

# Unit/reel designations and junk that Resolve sometimes returns in the
# "Camera Type"/"Camera #" field (e.g. "A", "B", "A1", "C2"). These are NOT
# camera models and must never overwrite a label or become a folder name
# (finding #16). A real model token is at least 3 chars and carries
# alphanumeric content.
_UNIT_DESIGNATION_RE = re.compile(r'^[A-Za-z]\d{0,2}$')


def _is_junk_camera_string(s: str) -> bool:
    """True if a Resolve camera string is a unit designation / junk and must
    NOT be accepted as a model label (finding #16).

    Rejects: unit/reel letters ('A', 'B', 'A1', 'C2'), anything shorter than
    3 chars, and strings with no alphanumeric content.
    """
    s = (s or "").strip()
    if len(s) < 3:
        return True
    if _UNIT_DESIGNATION_RE.match(s):
        return True
    if not any(ch.isalnum() for ch in s):
        return True
    return False


def _label_is_at_least_as_specific(new: str, existing: str) -> bool:
    """Return True if ``new`` is at least as specific as ``existing`` and may
    therefore overwrite it (finding #0).

    A new label may replace an existing one only when it does not DOWNGRADE
    specificity:
      - new == existing (idempotent), or
      - new is a more-specific variant of the existing family
        (new.startswith(existing), e.g. 'V-Raptor' -> 'V-Raptor XL X'), or
      - new and existing share a prefix family and new is no shorter
        (len(new) >= len(existing) with existing a prefix-family root).

    Crucially, a SHORTER label that is merely a prefix of the existing one
    (e.g. existing 'V-Raptor XL X', new 'V-Raptor') is a downgrade and is
    rejected.
    """
    new = (new or "").strip()
    existing = (existing or "").strip()
    if not new:
        return False
    if not existing:
        return True
    if new == existing:
        return True
    # New extends the existing family (more specific) — allow.
    if new.startswith(existing):
        return True
    # Existing extends the new family (new is less specific) — downgrade, reject.
    if existing.startswith(new):
        return False
    # Unrelated families: only allow if new is at least as long (avoid trading a
    # specific label for an equally-or-less-specific unrelated one).
    return len(new) >= len(existing)


def _sorted_model_map(model_map: dict):
    """Return MODEL_MAP items ordered longest-key-first so substring matching
    never lets a shorter keyword shadow a longer one (e.g. 'ILME-FX3' must not
    win over 'ILME-FX30') — finding #9."""
    return sorted(model_map.items(), key=lambda kv: -len(kv[0]))


def _model_key_in(key: str, text: str) -> bool:
    """True if model-map ``key`` occurs in ``text`` as a whole model number.

    Longest-first ordering stops a shorter KEY shadowing a longer key, but not
    a key matching inside a longer model that isn't in the map at all:
    'EOS C70' is a substring of 'EOS C700', 'EOS C50' of 'EOS C500', 'EOS R5'
    of 'EOS R50'. When the key ends in a digit, a digit straight after it means
    a different model, so that occurrence doesn't count. A trailing LETTER is
    still the same body family (Sony 'ILME-FX6V', Canon 'C200B'), so it does.
    """
    if not key:
        return False
    if not key[-1].isdigit():
        return key in text
    return re.search(re.escape(key) + r'(?!\d)', text) is not None


# ---------------------------------------------------------------------------
# Shared file-head reads + C-speed token pre-checks
# ---------------------------------------------------------------------------
#
# Several detectors (Blackmagic, Canon, Sony, ARRI) look at the first 128-512 KB
# of the same .mov/.mxf. _read_file_head keeps ONE entry — the file currently
# being classified — in the scan context so those detectors share a single
# disk read (memory stays bounded to one 512 KB head).
#
# The header scanners decode that head three ways (ascii / utf-16-be /
# utf-16-le, errors='ignore') before keyword matching. _head_may_contain is a
# SOUND pre-check: it returns False only when no decoding could contain any of
# the tokens, so callers can skip the decode entirely without ever changing a
# result:
#   * ascii + 'ignore' drops every byte >= 0x80, which is exactly
#     ``data.translate(None, _NON_ASCII_BYTES)``.
#   * utf-16 + 'ignore' drops invalid surrogate code units, which can JOIN the
#     characters around them ('A', <lone D800>, 'L' decodes to 'AL'). The byte
#     regexes allow any run of surrogate code units between token characters,
#     and match at either alignment, so they over-approximate the decoder.

_NON_ASCII_BYTES = bytes(range(0x80, 0x100))
_FILE_HEAD_KEY = "_current_file_head"
_HEAD_TOKEN_RE_CACHE: Dict[Tuple[str, ...], Tuple["re.Pattern", "re.Pattern"]] = {}


def _read_file_head(file_path: str, size: int, context: Optional[dict]) -> bytes:
    """First ``size`` bytes of ``file_path``, shared across detectors through a
    single-entry cache in ``context`` (the file currently being classified).

    A smaller request is served from a larger cached head; a larger one reads
    only the missing remainder. Raises OSError like ``open``/``read`` would, so
    callers keep their own exception handling."""
    if context is None:
        with open(file_path, 'rb') as f:
            return f.read(size)
    entry = context.get(_FILE_HEAD_KEY)
    if entry is not None and entry[0] == file_path:
        _, data, at_eof = entry
        if len(data) >= size:
            return data[:size] if len(data) > size else data
        if at_eof:
            return data
        with open(file_path, 'rb') as f:
            f.seek(len(data))
            more = f.read(size - len(data))
        data = data + more
    else:
        with open(file_path, 'rb') as f:
            data = f.read(size)
    context[_FILE_HEAD_KEY] = (file_path, data, len(data) < size)
    return data


def _utf16_token_patterns(tokens: Tuple[str, ...]) -> Tuple["re.Pattern", "re.Pattern"]:
    cached = _HEAD_TOKEN_RE_CACHE.get(tokens)
    if cached is not None:
        return cached
    sep_be = rb'(?:[\xd8-\xdf][\x00-\xff])*'
    sep_le = rb'(?:[\x00-\xff][\xd8-\xdf])*'
    be_alts, le_alts = [], []
    for tok in tokens:
        chars = [re.escape(c.encode('ascii')) for c in tok]
        be_alts.append(sep_be.join(b'\x00' + c for c in chars))
        le_alts.append(sep_le.join(c + b'\x00' for c in chars))
    pats = (re.compile(b'|'.join(be_alts)), re.compile(b'|'.join(le_alts)))
    _HEAD_TOKEN_RE_CACHE[tokens] = pats
    return pats


def _head_may_contain(data: bytes, tokens: Tuple[str, ...]) -> bool:
    """False only when NONE of the ascii ``tokens`` can appear in any of
    ``data``'s ascii / utf-16-be / utf-16-le ('ignore') decodings."""
    ascii_view = data.translate(None, _NON_ASCII_BYTES)
    for tok in tokens:
        if tok.encode('ascii') in ascii_view:
            return True
    be_re, le_re = _utf16_token_patterns(tokens)
    return be_re.search(data) is not None or le_re.search(data) is not None


# Shape a well-formed (but unmapped) camera model token must have to be trusted
# as a folder-name component. Anything else falls back to the generic ecosystem
# label so the safety gate can route it to review (findings #6, #55, #62).
_CLEAN_MODEL_TOKEN_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 .\-]{0,19}$')


def _clean_model_token(raw: str) -> Optional[str]:
    """Normalize and validate a raw model token captured from a header/sidecar.

    Strips surrounding whitespace, truncates at the first control/NUL byte
    region (callers pass already-decoded text), collapses internal whitespace,
    and validates against a conservative model-shape regex. Returns the cleaned
    token, or None if it doesn't look like a real short model name (findings
    #6, #55, #62)."""
    if not raw:
        return None
    s = raw.strip()
    # Collapse internal whitespace runs to single spaces.
    s = re.sub(r'\s+', ' ', s).strip()
    if not s:
        return None
    if not _CLEAN_MODEL_TOKEN_RE.match(s):
        return None
    return s


# ============================================================================
# RED DETECTOR
# ============================================================================

class REDDetector(BaseDetector):
    """Detects RED cameras. .r3d extension is definitive."""

    # RED camera model keywords → friendly label
    # Ordered longest-first to prevent substring shadowing.
    # Both "KOMODO X" (space, RED's own header convention — KOMODO 6K /
    # KOMODO S35) and "KOMODO-X" (hyphen, marketing) are listed for safety
    # since I haven't verified Komodo-X header bytes against a real file.
    # Same precaution for V-RAPTOR variants.
    MODEL_MAP = {
        "V-RAPTOR XL [X]": "V-Raptor XL X",
        "V-RAPTOR XL X": "V-Raptor XL X",
        "V-RAPTOR XL-X": "V-Raptor XL X",
        "V-RAPTOR XL": "V-Raptor XL",
        "V-RAPTOR [X]": "V-Raptor X",
        "V-RAPTOR X": "V-Raptor X",
        "V-RAPTOR-X": "V-Raptor X",
        "V-RAPTOR": "V-Raptor",
        "KOMODO-X": "Komodo-X",
        "KOMODO X": "Komodo-X",
        "KOMODO": "Komodo 6K",
        "MONSTRO": "Monstro",
        "HELIUM": "Helium",
        "GEMINI": "Gemini",
        "DRAGON": "Dragon",
        "WEAPON": "Weapon",
        "EPIC-W": "Epic-W",
        "EPIC-X": "Epic-X",
        "EPIC-M": "Epic-M",
        "SCARLET-W": "Scarlet-W",
        "SCARLET-X": "Scarlet-X",
        "RAVEN": "Raven",
        "RANGER": "Ranger",
        "RED ONE": "RED ONE",
        # Shared body PLATFORM tag (NOT a model) — Komodo and V-Raptor both
        # report "DSMC3" in their metadata blobs. It must rank BELOW every
        # concrete model above so a real model keyword wins; only used as a
        # last-resort fallback when no concrete model matched (finding #61).
        # Header/Resolve scans use _sorted_model_map (longest-first), so list
        # order alone is not enough — _read_model_from_header explicitly skips
        # the platform tag if a concrete model also matched (see below).
        "DSMC3": "DSMC3",
    }

    # Serial-number prefix → model. RED encodes the camera body in the first
    # few characters of the serial, which is a reliable secondary signal when
    # the marketing string in the header is generic or ambiguous. Checked
    # AFTER the keyword scan; upgrades the result when more specific within
    # the same family (e.g. keyword "Komodo" + serial "KXBK..." → Komodo-X).
    # All entries below are verified against real files unless noted.
    SERIAL_PREFIX_MAP = {
        "KMDBK": "Komodo 6K",  # OG Komodo Black — verified (KMDBK022540, KMDBK015014)
        "KXBK":  "Komodo-X",   # Komodo-X — verified (KXBK1009894)
        # V-Raptor serial prefixes — not yet verified against real files,
        # leave out rather than guess wrong (keyword scan covers them)
    }

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        ext = file_path.suffix.lower()
        if ext != '.r3d':
            return []
        evidence = [DetectionEvidence(
            method="extension",
            source=".r3d",
            confidence="definitive",
            camera_type="RED",
            camera_label=None,
        )]

        # Sniff the R3D header for the camera model (RED embeds the model
        # name in plain text, e.g. "KOMODO 6K", "V-RAPTOR XL") so cards show
        # a real model label at scan time rather than just "RED".
        model = self._read_model_from_header(file_path, context)
        if model:
            evidence.append(DetectionEvidence(
                method="header_bytes",
                source=f"R3D header model={model}",
                confidence="definitive",
                camera_type="RED",
                camera_label=model,
            ))

        return evidence

    def _read_model_from_header(self, file_path: Path, context: dict) -> Optional[str]:
        """Read the first 64 KB of an .R3D file and resolve the camera model.

        Two independent signals are checked in the bytes:
          1. Marketing string from MODEL_MAP (e.g. "KOMODO 6K", "V-RAPTOR XL")
          2. Serial-number prefix from SERIAL_PREFIX_MAP (e.g. "KMDBK" → Komodo)

        The serial prefix is a more reliable body identifier than the marketing
        string (e.g. a Komodo-X file might still contain "KOMODO 6K" as the
        sensor description). When both signals are present and disagree, the
        serial wins — but only if its label is in the same family as the
        keyword match, to avoid hallucinating an entirely different camera
        from a stray ASCII collision.

        All segments inside one .RDC folder belong to the same clip recorded
        on the same camera, so we cache by the containing .RDC (or by the
        file's parent if the offload was stripped of its .RDC wrapper).
        """
        cache = context.setdefault('red_model_cache', {})

        # Cache key: prefer the .RDC parent so all segments share one read
        parent = file_path.parent
        if parent.suffix.upper() == ".RDC":
            cache_key = str(parent)
        else:
            # Fall back to a per-clip stem so loose offloads still cache
            m = re.match(r'^(.+)_\d{3}\.r3d$', file_path.name, re.IGNORECASE)
            cache_key = str(parent / m.group(1)) if m else str(file_path)

        if cache_key in cache:
            return cache[cache_key]

        keyword_model: Optional[str] = None
        serial_model: Optional[str] = None
        try:
            with open(file_path, 'rb') as f:
                head = f.read(64 * 1024)
            head_upper = head.upper()

            # Signal 1: marketing-name keyword (longest-first)
            for keyword, label in _sorted_model_map(self.MODEL_MAP):
                if keyword.upper().encode('ascii') in head_upper:
                    keyword_model = label
                    break

            # Signal 2: serial prefix (KMDBK022540 → "Komodo")
            for prefix, label in self.SERIAL_PREFIX_MAP.items():
                # Anchor on prefix followed by digits so we don't match random
                # bytes that happen to contain the prefix substring
                pattern = prefix.encode('ascii') + br'\d{4,}'
                if re.search(pattern, head_upper):
                    serial_model = label
                    break
        except (OSError, IOError):
            pass

        # Reconcile the two signals. The serial prefix is the authoritative body
        # identifier (the marketing string in the header is often a generic
        # sensor/platform label — a Komodo-X file can still contain "KOMODO 6K").
        # The friendly labels for two bodies in the SAME family don't necessarily
        # share a string prefix ("Komodo 6K" vs "Komodo-X"), so the old
        # startswith() family test silently failed (finding #26). Compare on a
        # normalized family BASE instead: when the serial resolves to a model in
        # the same family as the keyword match, the serial wins (it is the
        # reliable body identifier). Only when they disagree ACROSS families do we
        # keep the keyword, to avoid a stray ASCII serial collision hallucinating
        # an unrelated camera.
        result = keyword_model
        if serial_model:
            if not keyword_model:
                result = serial_model
            elif self._model_family(serial_model) == self._model_family(keyword_model):
                # Same family — serial is authoritative for the exact body
                # (e.g. keyword "Komodo 6K" + serial "Komodo-X" → Komodo-X).
                result = serial_model
            # else: disagree across families — trust keyword

        cache[cache_key] = result
        return result

    @staticmethod
    def _model_family(label: str) -> str:
        """Normalize a RED model label to its body-family base for reconciling
        the keyword vs serial signals (finding #26).

        Two labels in the same family ("Komodo 6K", "Komodo-X") collapse to the
        same base ("KOMODO") so the serial — the reliable body identifier — can
        override a generic keyword match within that family. Strips trailing
        variant tokens (resolution like "6K"/"8K"/"S35", "-X"/" X" suffixes,
        separators) and uppercases.
        """
        base = (label or "").upper()
        # Drop everything after the first family word boundary: separators,
        # resolution tags, and X/XL variant suffixes are not family-defining.
        base = re.split(r'[\s\-]', base, maxsplit=1)[0]
        return base.strip()

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if cam_type != "RED":
            return False
        return self._apply_resolve_model_evidence(
            camera_str, result,
            ecosystem="RED",
            model_map=self.MODEL_MAP,
            generic_labels=("RED",),
        )


# ============================================================================
# BLACKMAGIC DETECTOR
# ============================================================================

class BlackmagicDetector(BaseDetector):
    """Detects Blackmagic cameras. .braw is definitive; MOV requires header check."""

    # Blackmagic camera model keywords → friendly label
    # Ordered longest-first to prevent substring shadowing
    MODEL_MAP = {
        "URSA Cine Immersive": "URSA Cine Immersive",
        "URSA Cine 17K 65": "URSA Cine 17K 65",
        "URSA Cine 12K LF": "URSA Cine 12K LF",
        "URSA Cine": "URSA Cine",
        "URSA Mini Pro 12K": "URSA Mini Pro 12K",
        "URSA Mini Pro G2": "URSA Mini Pro G2",
        "URSA Mini Pro": "URSA Mini Pro",
        "URSA Mini": "URSA Mini",
        "URSA Broadcast G2": "URSA Broadcast G2",
        "URSA Broadcast": "URSA Broadcast",
        "PYXIS": "Pyxis",
        "Pocket Cinema Camera 6K Pro": "BMPCC 6K Pro",
        "Pocket Cinema Camera 6K G2": "BMPCC 6K G2",
        "Pocket Cinema Camera 6K": "BMPCC 6K",
        "Pocket Cinema Camera 4K": "BMPCC 4K",
        "BMPCC": "BMPCC",
        "Micro Cinema": "Micro Cinema",
        "Video Assist 12G HDR": "Video Assist 12G HDR",
        "Video Assist 7\" 12G HDR": "Video Assist 7\" 12G HDR",
        "Video Assist 5\" 12G HDR": "Video Assist 5\" 12G HDR",
        "Video Assist": "Video Assist",
    }

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        ext = file_path.suffix.lower()
        evidence = []

        if ext == '.braw':
            evidence.append(DetectionEvidence(
                method="extension",
                source=".braw",
                confidence="definitive",
                camera_type="Blackmagic",
                camera_label=None,
            ))
            # Sniff BRAW header for camera model — model lives in the moov
            # atom near the END of the file (BRAW uses MP4/QuickTime layout
            # with mdat first). Without this, reorganize would dump every
            # Blackmagic clip into a generic "Blackmagic" folder rather than
            # "URSA Cine Immersive" / "BMPCC 6K Pro" / etc.
            _, model = self._read_blackmagic_metadata(str(file_path), context)
            if model:
                evidence.append(DetectionEvidence(
                    method="header_bytes",
                    source=f"BRAW metadata model={model}",
                    confidence="definitive",
                    camera_type="Blackmagic",
                    camera_label=model,
                ))
            return evidence

        # Check MOV files for blackmagic-design metadata
        if ext == '.mov':
            # An iPhone/iPad recording made with the Blackmagic Camera iOS app
            # carries the 'blackmagic-design' marker (its com.blackmagic-design
            # keys) but is PHONE footage — AppleDetector owns it. Stand down so
            # the two can never conflict (cheap, cached atom-header walk).
            if _is_apple_device_file(str(file_path), context):
                return evidence
            # Only check MOVs that don't match cinema clip naming (those are likely ARRI)
            # or that were passed to us explicitly
            is_bmd, model = self._read_blackmagic_metadata(str(file_path), context)
            if is_bmd:
                evidence.append(DetectionEvidence(
                    method="header_bytes",
                    source="blackmagic-design metadata in MOV",
                    confidence="strong",
                    camera_type="Blackmagic",
                    camera_label=None,
                ))
                if model:
                    evidence.append(DetectionEvidence(
                        method="header_bytes",
                        source=f"BMD MOV metadata model={model}",
                        confidence="strong",
                        camera_type="Blackmagic",
                        camera_label=model,
                    ))

        return evidence

    def _check_blackmagic_mov(self, file_path: str, context: dict) -> bool:
        """Backward-compatible boolean check (kept in case anything calls it)."""
        is_bmd, _ = self._read_blackmagic_metadata(file_path, context)
        return is_bmd

    def _read_blackmagic_metadata(self, file_path: str, context: dict) -> Tuple[bool, Optional[str]]:
        """
        Read the head (and, when warranted, the tail) of a Blackmagic file.

        Returns (is_blackmagic, model):
          - is_blackmagic: True if the 'blackmagic-design' marker is present
            (always True for .braw since they're definitively Blackmagic;
            this matters mainly for .mov disambiguation)
          - model: friendly label from MODEL_MAP if a model keyword is found
            in the bytes, else None

        I/O strategy (finding #53): the 4 MB tail read is expensive on slow /
        networked DIT shuttle drives, and DETECTORS runs this for EVERY .mov
        before ARRI is consulted — so an ARRI ProRes card would pay it on every
        clip for nothing. We therefore:
          - .braw: always read the tail (the moov with the model lives at the
            END of a BRAW), since the extension already makes it definitively BMD.
          - .mov: read only the 128 KB head first. Read the tail ONLY when the
            head shows a plausible Blackmagic signal (a 'blackmagic' fragment).
            A real ARRI/other ProRes .mov contains no such fragment anywhere, so
            skipping its tail does not change the result (is_blackmagic stays
            False) — it just avoids the read. The 'blackmagic-design' marker
            "tends to live early in the moov" for BMD MOVs, so a genuine BMD .mov
            is still detected from the head fragment.

        Marker / keyword matching searches the head and tail SEPARATELY rather
        than joining them with a separator byte (finding #52): the old
        ``head + b'\\x00' + tail`` join could split a marker or model keyword
        straddling the 128 KB seam and yield a false negative. Each region is
        also decoded ascii / utf-16-be / utf-16-le before keyword matching so a
        model name stored as UTF-16 in the moov is not missed (finding #51).

        Cached by file path in the shared 'bmd_mov_cache' context dict.
        """
        cache = context.setdefault('bmd_mov_cache', {})
        if file_path in cache:
            return cache[file_path]

        marker = b'blackmagic-design'
        head_size = 128 * 1024
        tail_size = 4 * 1024 * 1024
        is_braw = Path(file_path).suffix.lower() == '.braw'

        # Each scanned region is searched independently so a marker/keyword that
        # straddles the head/tail boundary is never split (finding #52). The tail
        # also OVERLAPS the head by (len(marker)-1) bytes so a marker landing
        # exactly on the 128 KB seam is fully present in the tail region.
        regions: List[bytes] = []
        try:
            file_size = os.path.getsize(file_path)
            # The head is shared with the other header detectors (one read).
            head = _read_file_head(file_path, head_size, context)
            regions.append(head)
            # Decide whether the expensive tail read is worth it (finding
            # #53). For .braw the model lives in the END moov, so always
            # read. For .mov, read the tail only when the head shows a
            # plausible Blackmagic signal: a 'blackmagic' fragment anywhere,
            # OR a partial prefix of the marker at the very end of the head
            # (the seam case). A real ARRI/other ProRes .mov has neither, so
            # its tail is skipped without changing the result.
            want_tail = is_braw or self._head_has_bmd_signal(head, marker)
            if want_tail and file_size > head_size:
                overlap = len(marker) - 1
                seek_back = min(tail_size, file_size - head_size + overlap)
                with open(file_path, 'rb') as f:
                    f.seek(-seek_back, 2)
                    regions.append(f.read())
        except (OSError, IOError):
            cache[file_path] = (False, None)
            return (False, None)

        is_blackmagic = is_braw or any(marker in region for region in regions)

        model: Optional[str] = None
        if is_blackmagic:
            model = self._scan_model_in_regions(regions)

        cache[file_path] = (is_blackmagic, model)
        return (is_blackmagic, model)

    @staticmethod
    def _head_has_bmd_signal(head: bytes, marker: bytes) -> bool:
        """Cheap gate (finding #53) for whether a .mov's expensive tail read is
        worthwhile. True when the 128 KB head already contains a 'blackmagic'
        fragment, OR ends with a partial prefix of the marker (a marker
        straddling the head/tail seam — finding #52). Real ARRI/other ProRes
        heads contain neither, so their tail read is skipped."""
        if b'blackmagic' in head.lower():
            return True
        # Marker straddling the seam: the head may end with a prefix of it.
        tail_slice = head[-(len(marker) - 1):].lower()
        for cut in range(len(marker) - 1, 3, -1):
            if tail_slice.endswith(marker[:cut].lower()):
                return True
        return False

    def _scan_model_in_regions(self, regions: List[bytes]) -> Optional[str]:
        """Find a MODEL_MAP keyword in any scanned byte region, decoding each
        region as ascii / utf-16-be / utf-16-le (finding #51) and matching
        longest-first so a shorter model can't shadow a longer one."""
        models_sorted = _sorted_model_map(self.MODEL_MAP)
        for region in regions:
            texts = (
                region.decode('ascii', errors='ignore'),
                region.decode('utf-16-be', errors='ignore'),
                region.decode('utf-16-le', errors='ignore'),
            )
            for text in texts:
                for keyword, label in models_sorted:
                    if keyword in text:
                        return label
        return None

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if cam_type != "Blackmagic":
            return False
        return self._apply_resolve_model_evidence(
            camera_str, result,
            ecosystem="Blackmagic",
            model_map=self.MODEL_MAP,
            generic_labels=("Blackmagic",),
        )


# ============================================================================
# CANON DETECTOR
# ============================================================================

class CanonDetector(BaseDetector):
    """
    Detects Canon cinema cameras.
    Handles Canon_MXF (.mxf in CONTENTS/CLIPS), Canon_CRM (.crm), Canon_MP4 (DCIM .mp4).
    Evidence: extension, path structure, XML sidecar, MIF binary, CRM header, Resolve metadata.
    """

    # Canon model name → friendly label mapping
    MODEL_MAP = {
        "EOS C500 Mark II": "C500Mk2",
        "EOS C300 Mark III": "C300Mk3",
        "EOS C300 Mark II": "C300Mk2",
        "EOS C400": "C400",
        "EOS C200": "C200",
        "EOS C80": "C80",
        "EOS C70": "C70",
        "EOS C50": "C50",
        "EOS R5 Mark II": "R5Mk2",
        "EOS R5m2": "R5Mk2",
        "EOS R5 C": "R5C",
        "EOS R5C": "R5C",
        "EOS R5": "R5",
    }

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        ext = file_path.suffix.lower()
        path_str = str(file_path)
        evidence = []

        # --- CRM: Cinema RAW Light (definitive Canon) ---
        if ext == '.crm':
            evidence.append(DetectionEvidence(
                method="extension",
                source=".crm",
                confidence="definitive",
                camera_type="Canon_CRM",
            ))
            # Try CRM header for model
            model = self._detect_model_from_crm(str(file_path))
            if model:
                evidence.append(DetectionEvidence(
                    method="header_bytes",
                    source=f"CRM header: Canon EOS {model}",
                    confidence="definitive",
                    camera_type="Canon_CRM",
                    camera_label=model,
                ))
            return evidence

        # --- MXF in Canon structure: CONTENTS/CLIPS (standard) or CLIPSxxx (DIT-flattened) ---
        if ext == '.mxf':
            in_standard = '/CONTENTS/CLIPS' in path_str
            in_flattened = bool(re.search(r'/CLIPS\d+/', path_str))
            has_canon_name = '_CANON' in file_path.name.upper()
            if in_standard or in_flattened or has_canon_name:
                if in_standard:
                    source, confidence = "/CONTENTS/CLIPS", "definitive"
                elif in_flattened:
                    source, confidence = "/CLIPSxxx (flattened)", "definitive"
                else:
                    source, confidence = "_CANON in filename", "strong"
                evidence.append(DetectionEvidence(
                    method="path_structure" if (in_standard or in_flattened) else "naming_pattern",
                    source=source,
                    confidence=confidence,
                    camera_type="Canon_MXF",
                ))
                # Model: XML sidecar → INDEX.MIF → MXF header (first hit wins).
                model, model_source = self._detect_mxf_model(str(file_path), context)
                if model:
                    evidence.append(DetectionEvidence(
                        method="header_bytes" if model_source == "MXF header" else "sidecar",
                        source=f"{model_source}: {model}",
                        confidence="definitive",
                        camera_type="Canon_MXF",
                        camera_label=model,
                    ))
                return evidence

            # --- Stripped/flattened Canon MXF (finding #8) ---
            # No /CONTENTS/CLIPS, no /CLIPSxxx/, no _CANON. On stripped DIT
            # drives a Canon XF-AVC card can lose all of these markers while
            # keeping cinema clip names (A003C012...) that ARRI's shared-naming
            # path would otherwise claim. Probe the MXF header for a 'Canon EOS'
            # string; if present, emit STRONG Canon_MXF evidence so flattened
            # Canon beats ARRI's weak (inferred) cinema-naming guess.
            if CLIP_CARD_PATTERN.match(file_path.stem):
                has_canon_hdr, model = self._probe_canon_mxf_header(str(file_path), context)
                if has_canon_hdr:
                    evidence.append(DetectionEvidence(
                        method="header_bytes",
                        source="MXF header: Canon EOS marker (flattened)",
                        confidence="strong",
                        camera_type="Canon_MXF",
                    ))
                    if model:
                        evidence.append(DetectionEvidence(
                            method="header_bytes",
                            source=f"MXF header: Canon EOS {model}",
                            confidence="strong",
                            camera_type="Canon_MXF",
                            camera_label=model,
                        ))
                    return evidence
                # No Canon header marker → no Canon evidence; the clip remains
                # ambiguous (ARRI emits only inferred), so the safety gate routes
                # it to review rather than confidently claiming either brand.

        # --- MP4 in DCIM structure ---
        if ext == '.mp4' and '/DCIM/' in path_str:
            evidence.append(DetectionEvidence(
                method="path_structure",
                source="/DCIM/",
                confidence="definitive",
                camera_type="Canon_MP4",
            ))
            model = self._detect_model_from_mxf_header(str(file_path), context)
            if model:
                evidence.append(DetectionEvidence(
                    method="header_bytes",
                    source=f"MP4 header: Canon EOS {model}",
                    confidence="strong",
                    camera_type="Canon_MP4",
                    camera_label=model,
                ))
            return evidence

        # --- MP4 in XF-AVC reel structure: /XFVC/REEL_xxxx/ ---
        # Hybrid EOS bodies (R5 Mark II, R1) record video into XFVC/ reels
        # with a per-clip .CPF sidecar, keeping DCIM/ for stills only — so a
        # mixed stills+video card never has its video under DCIM. Current
        # cinema bodies (C400, C80, C50) use the same XFVC/REEL_xxxx layout
        # for XF-AVC S / XF-HEVC S .MP4 (XF-AVC .MXF stays in CONTENTS/CLIPS,
        # Cinema RAW Light in CRM/REEL_xxxx). A flattened
        # offload (XFVC wrapper stripped) still carries the _CANON clip name
        # and the CPF sidecar, which together are strong Canon evidence.
        if ext == '.mp4':
            in_xfvc = '/XFVC/' in path_str.upper()
            has_cpf = (file_path.with_suffix('.CPF').exists()
                       or file_path.with_suffix('.cpf').exists())
            has_canon_name = '_CANON' in file_path.name.upper()
            if in_xfvc or (has_cpf and has_canon_name):
                if in_xfvc:
                    method, source, confidence = "path_structure", "/XFVC/", "definitive"
                else:
                    method, source, confidence = "naming_pattern", "CPF sidecar + _CANON name", "strong"
                evidence.append(DetectionEvidence(
                    method=method,
                    source=source,
                    confidence=confidence,
                    camera_type="Canon_MP4",
                ))
                model = self._detect_model_from_mxf_header(str(file_path), context)
                if model:
                    evidence.append(DetectionEvidence(
                        method="header_bytes",
                        source=f"MP4 header: Canon EOS {model}",
                        confidence="strong",
                        camera_type="Canon_MP4",
                        camera_label=model,
                    ))
                return evidence

        return evidence

    # How much of a .CRM to read for the model string. Real C400 Cinema RAW
    # Light clips carry 'Canon EOS C400' in the CMT1 (TIFF) box at byte ~412,
    # right after a variable-length CNCV firmware-version box, so a 512-byte
    # read had almost no headroom. 64 KB covers the whole moov/uuid preamble.
    _CRM_HEADER_READ_BYTES = 65536

    def _detect_model_from_crm(self, crm_path: str) -> Optional[str]:
        """Read Canon model from the CRM file header (CMT1 box, first 64 KB).

        The captured 'Canon EOS ...' string is bounded and stops at the first
        NUL/control byte so we never grab hundreds of trailing serial/firmware
        bytes (finding #6). The token is then validated and normalized through
        the same longest-first MODEL_MAP matching as the MXF-header path; an
        unmapped-but-clean short token is kept, garbage falls back to the
        generic Canon ecosystem label so the safety gate can review it.
        """
        try:
            with open(crm_path, 'rb') as f:
                data = f.read(self._CRM_HEADER_READ_BYTES)
            # Non-greedy, length-bounded, and stop at the first non-printable
            # byte (NUL/control) — printable ASCII excluding space is [\x21-\x7e]
            # for the trailing run, but allow internal spaces explicitly via a
            # bounded capture that ends at a control byte.
            m = re.search(rb'Canon EOS ([\x20-\x7e]{1,40}?)(?:[\x00-\x1f]|$)', data)
            if not m:
                return None
            raw = m.group(1).decode('ascii', errors='ignore')
            return self._normalize_canon_model(raw)
        except Exception:
            pass
        return None

    def _normalize_canon_model(self, raw: str) -> Optional[str]:
        """Normalize a raw Canon model token (header/XML/MIF) into a friendly
        label using longest-first MODEL_MAP matching (findings #6, #55, #62).

        Order of attempts:
          1. Exact 'EOS <raw>' / '<raw>' MODEL_MAP key.
          2. Longest-first substring match against MODEL_MAP keys.
          3. A cleanly-shaped short token kept verbatim (e.g. future bodies).
          4. None → caller falls back to the generic Canon ecosystem label.
        """
        if not raw:
            return None
        s = re.sub(r'\s+', ' ', raw.strip()).strip()
        if not s:
            return None
        # Drop a leading "EOS " so both "EOS C400" and "C400" normalize alike.
        bare = s[4:].strip() if s.upper().startswith("EOS ") else s
        # 1. exact key lookups
        if f"EOS {bare}" in self.MODEL_MAP:
            return self.MODEL_MAP[f"EOS {bare}"]
        if bare in self.MODEL_MAP:
            return self.MODEL_MAP[bare]
        # 2. longest-first substring match against keys (handles trailing words).
        # Also test a separator-normalized "EOS <bare>" form so a non-standard
        # spelling ("R5  C", "R5-C") still resolves to the longer R5C key instead
        # of collapsing to the bare R5 token in step 3 (finding #27).
        hay = s.upper()
        hay_norm = re.sub(r'[\s \-]+', ' ', f"EOS {bare}".upper())
        for keyword, label in _sorted_model_map(self.MODEL_MAP):
            ku = keyword.upper()
            if _model_key_in(ku, hay) or _model_key_in(ku, hay_norm):
                return label
        # 3. cleanly-shaped unmapped token — cut at first space (model tokens
        # have no internal spaces except the mapped 'Mark' variants, already
        # handled above) and validate shape.
        candidate = bare.split(' ')[0].strip()
        token = _clean_model_token(candidate)
        if token:
            return token
        # 4. garbage → generic ecosystem (gate will review)
        return None

    def _detect_mxf_model(self, mxf_path: str, context: dict) -> Tuple[Optional[str], str]:
        """Model for a Canon .MXF plus where it came from, for the evidence
        trail: per-clip XML sidecar <ModelName>, then the card's INDEX.MIF,
        then the MXF header itself.

        Each source is tried independently. The MIF lookup caches per folder,
        and that cache used to short-circuit the header fallback: with no
        INDEX.MIF, clip 1 got its model from the header but clips 2+ hit the
        cached miss and came back generic, so the card's clips disagreed and it
        was gated for review. Real C400 XF-AVC sidecars are NewsML with no
        ModelName, so a card missing INDEX.MIF depends on the header for every
        clip.
        """
        model = self._detect_model_from_xml(mxf_path)
        if model:
            return model, "XML sidecar"
        model = self._detect_model_from_mif(mxf_path, context)
        if model:
            return model, "INDEX.MIF"
        model = self._detect_model_from_mxf_header(mxf_path, context)
        if model:
            return model, "MXF header"
        return None, ""

    def _detect_model_from_xml(self, mxf_path: str) -> Optional[str]:
        """Read Canon model from a <ModelName> in the XML sidecar alongside
        the MXF file. None when there's no sidecar or it names no model."""
        xml_path = Path(mxf_path).with_suffix('.XML')
        if not xml_path.exists():
            xml_path = Path(mxf_path).with_suffix('.xml')
        if not xml_path.exists():
            return None

        try:
            import xml.etree.ElementTree as ET
            tree = ET.parse(str(xml_path))
            root = tree.getroot()
            # Namespace-agnostic search: Canon sidecars are always namespaced,
            # and the URI is versioned/varies across firmware, so a fixed-URI
            # lookup or a plain './/ModelName' both fail (finding #56). Match on
            # the local tag name instead.
            model_text = None
            for el in root.iter():
                tag = el.tag
                local = tag.rsplit('}', 1)[-1] if '}' in tag else tag
                if local == 'ModelName' and el.text and el.text.strip():
                    model_text = el.text.strip()
                    break
            if model_text:
                # Normalize through longest-first matching so unmapped-but-clean
                # models produce consistent labels (finding #62).
                label = self._normalize_canon_model(model_text)
                if label:
                    return label
        except Exception:
            pass

        return None

    def _detect_model_from_mxf_header(self, mxf_path: str, context: dict) -> Optional[str]:
        """Read Canon model from MXF file header metadata.

        Canon cinema cameras embed the product/model name in the MXF header
        partition as ASCII or UTF-16BE strings (e.g. "Canon EOS C400",
        "Canon EOS C300 Mark III"). Cached per-folder since every clip on a
        card is shot on the same body. Only a POSITIVE result short-circuits
        (finding #58): a prior miss does not poison sibling clips that might
        carry the model string within their first 512 KB.
        """
        folder_key = str(Path(mxf_path).parent)
        mxf_cache = context.setdefault('mxf_header_cache', {})
        cached = mxf_cache.get(folder_key)
        if cached:
            return cached

        try:
            data = _read_file_head(mxf_path, 524288, context)  # 512KB — MXF header partition
        except Exception as e:
            log.debug(f"MXF header read failed for {mxf_path}: {e}")
            mxf_cache[folder_key] = None
            return None

        # Every MODEL_MAP key and the unmapped 'Canon EOS ...' pattern contain
        # the literal 'EOS' (separator normalization never creates it), so a
        # head without 'EOS' in any decoding can't match.
        if not _head_may_contain(data, ("EOS",)):
            mxf_cache[folder_key] = None
            return None

        # UTF-16BE is how MXF stores UTF strings per SMPTE 377M; also try ASCII.
        candidates = [
            data.decode('utf-16-be', errors='ignore'),
            data.decode('ascii', errors='ignore'),
            data.decode('utf-16-le', errors='ignore'),
        ]

        # Longest model names first to avoid substring shadowing
        # ("C300 Mark III" before "C300 Mark II").
        models_sorted = _sorted_model_map(self.MODEL_MAP)

        for text in candidates:
            # Normalize separators BEFORE matching (finding #27): a header that
            # encodes "EOS R5 C" with a non-standard separator ("EOS R5  C",
            # "EOS R5-C", NBSP, tab) must not collapse to the shorter "EOS R5"
            # key — R5 and R5C are different bodies. Collapse any whitespace /
            # NBSP / hyphen run between alphanumerics to a single space so the
            # longest-first "EOS R5 C" key matches before "EOS R5".
            norm = re.sub(r'[\s \-]+', ' ', text)
            for model_name, label in models_sorted:
                if _model_key_in(model_name, text) or _model_key_in(model_name, norm):
                    mxf_cache[folder_key] = label
                    log.info(f"MXF header detection: '{model_name}' → '{label}' from {mxf_path}")
                    return label

            # Unknown-but-recognizable Canon EOS model: capture the raw name,
            # then normalize/validate (finding #55) so trailing firmware/lens
            # words don't survive into the folder label.
            m = re.search(r'Canon EOS ([A-Z0-9][A-Za-z0-9 ]{1,30})', text)
            if m:
                label = self._normalize_canon_model(m.group(1))
                if label:
                    mxf_cache[folder_key] = label
                    log.info(f"MXF header detection (unmapped): '{m.group(1).strip()}' → '{label}' from {mxf_path}")
                    return label

        mxf_cache[folder_key] = None
        return None

    def _probe_canon_mxf_header(self, mxf_path: str, context: dict) -> Tuple[bool, Optional[str]]:
        """Probe an MXF header for a positive Canon signal (finding #8).

        Returns (is_canon, model):
          - is_canon: True only when a literal 'Canon EOS' / 'Canon ' marker is
            present in the header bytes (a model-map substring alone is NOT
            enough — it could collide with unrelated bytes).
          - model: friendly label if resolvable, else None.

        Cached per parent folder (one body per card). Shares the
        'canon_probe_cache' context dict. Only a COMPLETE positive
        ((True, <model>)) short-circuits (finding #58): a cached (False, None)
        or model-less (True, None) does not poison a sibling clip that might
        still surface the Canon marker / model within its own first 512 KB.
        """
        folder_key = str(Path(mxf_path).parent)
        cache = context.setdefault('canon_probe_cache', {})
        cached = cache.get(folder_key)
        if cached and cached[0] and cached[1]:
            return cached

        try:
            data = _read_file_head(mxf_path, 524288, context)
        except Exception:
            cache[folder_key] = (False, None)
            return (False, None)

        # is_canon needs 'Canon EOS' / 'Canon Cinema' in some decoding.
        if not _head_may_contain(data, ("Canon",)):
            result = (False, None)
            cache[folder_key] = result
            return result

        texts = [
            data.decode('utf-16-be', errors='ignore'),
            data.decode('ascii', errors='ignore'),
            data.decode('utf-16-le', errors='ignore'),
        ]
        is_canon = False
        model: Optional[str] = None
        for text in texts:
            if 'Canon EOS' in text or 'Canon Cinema' in text:
                is_canon = True
                m = re.search(r'Canon EOS ([A-Z0-9][A-Za-z0-9 ]{1,30})', text)
                if m:
                    model = self._normalize_canon_model(m.group(1))
                if model:
                    break
        result = (is_canon, model)
        cache[folder_key] = result
        return result

    def _detect_model_from_mif(self, mxf_path: str, context: dict) -> Optional[str]:
        """Read Canon model from INDEX.MIF binary in CLIPS folder.

        Cached per folder, misses included: a miss only means "no model from
        the MIF" — the caller (_detect_mxf_model) still tries the MXF header
        for every clip."""
        clips_dir = Path(mxf_path).parent
        cache_key = str(clips_dir)
        mif_cache = context.get('mif_cache', {})
        if cache_key in mif_cache:
            return mif_cache[cache_key]

        mif_path = clips_dir / "INDEX.MIF"
        if not mif_path.exists():
            mif_cache[cache_key] = None
            context['mif_cache'] = mif_cache
            return None

        try:
            with open(mif_path, 'rb') as f:
                data = f.read(65536)

            idx = data.find(b'EOS ')
            if idx < 0:
                mif_cache[cache_key] = None
                context['mif_cache'] = mif_cache
                return None

            try:
                end = data.index(0, idx, idx + 100)
            except ValueError:
                end = idx + 30
            model_str = data[idx:end].decode('ascii', errors='ignore').strip()

            # Normalize via longest-first matching so 'EOS <model>' and unmapped
            # short tokens resolve consistently with the header/XML paths
            # (finding #62) instead of requiring an exact MODEL_MAP key.
            result = self._normalize_canon_model(model_str)
            if result:
                mif_cache[cache_key] = result
                context['mif_cache'] = mif_cache
                log.info(f"MIF detection: '{model_str}' → '{result}' from {mif_path}")
                return result
        except Exception as e:
            log.debug(f"MIF detection failed for {mif_path}: {e}")

        mif_cache[cache_key] = None
        context['mif_cache'] = mif_cache
        return None

    _CANON_GENERIC_LABELS = ("Canon_MXF", "Canon_CRM", "Canon_MP4", "Canon")

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if not cam_type.startswith("Canon") and cam_type not in self.MODEL_MAP.values():
            return False
        # Preserve the specific Canon ecosystem type on the evidence; when the
        # detection has already been refined to a model label, fall back to the
        # MXF ecosystem token.
        ecosystem = cam_type if cam_type.startswith("Canon") else "Canon_MXF"
        return self._apply_resolve_model_evidence(
            camera_str, result,
            ecosystem=ecosystem,
            model_map=self.MODEL_MAP,
            generic_labels=self._CANON_GENERIC_LABELS,
        )


# ============================================================================
# SONY DETECTOR
# ============================================================================

class SonyDetector(BaseDetector):
    """
    Detects Sony cameras. M4ROOT/CLIP and XDROOT/Clip path structures.
    Evidence: path structure, MEDIAPRO.XML sidecar, Resolve metadata.
    """

    # Sony systemKind → friendly label mapping
    MODEL_MAP = {
        "ILME-FX3": "FX3",
        "ILME-FX3A": "FX3",
        "ILME-FX6": "FX6",
        "ILME-FX6V": "FX6",
        "ILME-FX9": "FX9",
        "ILME-FX30": "FX30",
        "ILCE-7SM3": "A7SIII",
        "ILCE-7SM4": "A7SIV",
        "ILCE-7M4": "A7IV",
        "ILCE-7RM5": "A7RV",
        "ILCE-1": "A1",
        "ILCE-9M3": "A9III",
        "MPC-3628": "Venice2",
        "MPC-3626": "Venice2",
        "MPC-3610": "Venice",
        "MPC-2610": "Venice",
        "MPC-2510": "Venice2",
        "PMW-F55": "F55",
        "PXW-FX9": "FX9",
        "PXW-FS7M2": "FS7II",
        "PXW-FS5M2": "FS5II",
        "PXW-Z280": "Z280",
        "PXW-Z190": "Z190",
    }

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        path_str = str(file_path)
        evidence = []

        # Check M4ROOT/CLIP or XDROOT/Clip path structure
        is_sony = False
        if '/M4ROOT/CLIP/' in path_str or '/M4ROOT/clip/' in path_str:
            is_sony = True
            evidence.append(DetectionEvidence(
                method="path_structure",
                source="/M4ROOT/CLIP/",
                confidence="definitive",
                camera_type="Sony",
            ))
        elif '/XDROOT/Clip/' in path_str or '/XDROOT/clip/' in path_str:
            is_sony = True
            evidence.append(DetectionEvidence(
                method="path_structure",
                source="/XDROOT/Clip/",
                confidence="definitive",
                camera_type="Sony",
            ))

        if not is_sony:
            # Fallback: check for Sony Non-Real Time Meta XML sidecar.
            # DITs sometimes strip M4ROOT when organizing offloads, leaving
            # MP4 files in a bare CLIP/ folder. The XML sidecar (e.g.,
            # C001C001_260203PUM01.XML) contains <Device manufacturer="Sony"
            # modelName="ILME-FX3"/> which definitively identifies the camera.
            ext = file_path.suffix.lower()
            if ext in ('.mp4', '.mxf', '.mov'):
                model = self._detect_model_from_clip_xml(file_path)
                if model:
                    evidence.append(DetectionEvidence(
                        method="sidecar",
                        source=f"Sony clip XML: {model}",
                        confidence="definitive",
                        camera_type="Sony",
                        camera_label=model,
                    ))
                    return evidence

                # Stripped XDROOT/M4ROOT drive (finding #57): the path markers
                # are gone, but a Sony MEDIAPRO.XML may still sit at the card
                # root. Surface the clip as Sony rather than dropping it — STRONG
                # if a model resolves, otherwise INFERRED ecosystem so the
                # needs_review gate flags it for user assignment.
                is_sony_mp, mp_model = self._find_sony_mediapro(file_path, context)
                if is_sony_mp:
                    if mp_model:
                        evidence.append(DetectionEvidence(
                            method="sidecar",
                            source=f"MEDIAPRO.XML (no path marker): systemKind → {mp_model}",
                            confidence="strong",
                            camera_type="Sony",
                            camera_label=mp_model,
                        ))
                    else:
                        evidence.append(DetectionEvidence(
                            method="sidecar",
                            source="MEDIAPRO.XML (no path marker, model unresolved)",
                            confidence="inferred",
                            camera_type="Sony",
                        ))
                        # The header may still name the body (finding #57).
                        hdr_model = self._detect_model_from_file_header(str(file_path), context)
                        if hdr_model:
                            evidence.append(DetectionEvidence(
                                method="header_bytes",
                                source=f"file header (MEDIAPRO.XML present): {hdr_model}",
                                confidence="strong",
                                camera_type="Sony",
                                camera_label=hdr_model,
                            ))
                    return evidence

                # Stripped marker AND no MEDIAPRO.XML (finding #57): the Sony
                # model string written into the MXF/MP4 header still names the
                # body. Only a POSITIVE Sony model string counts (never a
                # guess), so other brands' clips are never claimed.
                # A folder of some other brand's clips misses every time, so
                # stop paying the 512 KB read after two misses in one folder.
                misses = context.setdefault('sony_stripped_header_misses', {})
                folder_key = str(file_path.parent)
                if ext in ('.mp4', '.mxf') and misses.get(folder_key, 0) < 2 and \
                        not _is_apple_device_file(str(file_path), context):
                    hdr_model = self._detect_model_from_file_header(str(file_path), context)
                    if not hdr_model:
                        misses[folder_key] = misses.get(folder_key, 0) + 1
                    if hdr_model:
                        evidence.append(DetectionEvidence(
                            method="header_bytes",
                            source=f"file header (no path marker): {hdr_model}",
                            confidence="strong",
                            camera_type="Sony",
                            camera_label=hdr_model,
                        ))
                        return evidence
            return []

        # Try MEDIAPRO.XML for specific model
        model = self._detect_model_from_mediapro(str(file_path))
        if model:
            evidence.append(DetectionEvidence(
                method="sidecar",
                source=f"MEDIAPRO.XML: systemKind → {model}",
                confidence="definitive",
                camera_type="Sony",
                camera_label=model,
            ))
            return evidence

        # Try per-clip NonRealTimeMeta XML sidecar ({stem}M01.XML)
        model = self._detect_model_from_clip_xml(file_path)
        if model:
            evidence.append(DetectionEvidence(
                method="sidecar",
                source=f"Sony clip XML: {model}",
                confidence="definitive",
                camera_type="Sony",
                camera_label=model,
            ))
            return evidence

        # Fallback: scan MXF/MP4 header for Sony systemKind strings
        model = self._detect_model_from_file_header(str(file_path), context)
        if model:
            evidence.append(DetectionEvidence(
                method="header_bytes",
                source=f"file header: {model}",
                confidence="strong",
                camera_type="Sony",
                camera_label=model,
            ))

        return evidence

    def _detect_model_from_file_header(self, file_path: str, context: dict) -> Optional[str]:
        """Scan first 512 KB for Sony model identifiers (ILME-, ILCE-, PXW-, etc.).

        Cached per folder since a card contains clips from a single body. Only a
        POSITIVE result is cached/returned early (finding #58): a prior miss
        (None) is not allowed to short-circuit a sibling clip — the model string
        may sit beyond the 512 KB window in the first clip but within it in
        another, so each clip gets a real chance to resolve before the folder is
        declared model-less.
        """
        folder_key = str(Path(file_path).parent)
        cache = context.setdefault('sony_header_cache', {})
        cached = cache.get(folder_key)
        if cached:
            return cached

        try:
            data = _read_file_head(file_path, 524288, context)
        except Exception:
            cache[folder_key] = None
            return None

        models_sorted = _sorted_model_map(self.MODEL_MAP)
        texts = [
            data.decode('ascii', errors='ignore'),
            data.decode('utf-16-be', errors='ignore'),
            data.decode('utf-16-le', errors='ignore'),
        ]
        for text in texts:
            for keyword, label in models_sorted:
                if keyword in text:
                    cache[folder_key] = label
                    log.info(f"Sony header detection: '{keyword}' → '{label}' from {file_path}")
                    return label
            m = re.search(r'\b(ILME-[A-Z0-9]+|ILCE-[A-Z0-9]+|PXW-[A-Z0-9]+|PMW-[A-Z0-9]+|MPC-[0-9]+)\b', text)
            if m:
                raw = m.group(1)
                label = self.MODEL_MAP.get(raw, raw)
                cache[folder_key] = label
                log.info(f"Sony header detection (unmapped): '{raw}' → '{label}' from {file_path}")
                return label

        cache[folder_key] = None
        return None

    def _detect_model_from_clip_xml(self, file_path: Path) -> Optional[str]:
        """Read Sony camera model from per-clip Non-Real Time Meta XML sidecar.

        Sony cameras write a companion XML for each clip:
            C001C001_260203PU.MP4  →  C001C001_260203PUM01.XML
        The XML contains <Device manufacturer="Sony" modelName="ILME-FX3"/>.

        HIJACK GUARD (finding #28 / HOLE 2): a same-stem {stem}M01.XML is treated
        as Sony evidence ONLY when its ROOT element is <NonRealTimeMeta> AND it
        carries <Device manufacturer="Sony" modelName=...>. The root-element
        check blocks a foreign document (ARRI/Canon) that happens to share the
        stem and carries a stray Sony Device. The namespace URI is NOT checked:
        genuine Sony NRT XML ships with no/versioned/foreign namespace URIs, and
        requiring a specific namespace string previously DROPPED real Sony clips
        (HOLE 2). The real signal is the NonRealTimeMeta root + Sony manufacturer.
        """
        stem = file_path.stem
        # Try the standard M01 sidecar naming
        xml_path = file_path.parent / f"{stem}M01.XML"
        if not xml_path.exists():
            xml_path = file_path.parent / f"{stem}M01.xml"
        if not xml_path.exists():
            return None

        try:
            import xml.etree.ElementTree as ET
            tree = ET.parse(str(xml_path))
            root = tree.getroot()

            # Root must be a NonRealTimeMeta document (namespace-agnostic). This
            # alone blocks a foreign-root XML carrying a stray Sony Device.
            root_tag = root.tag
            root_local = root_tag.rsplit('}', 1)[-1] if '}' in root_tag else root_tag
            if root_local != 'NonRealTimeMeta':
                return None

            # Namespace varies; find the Device element by local tag name.
            device = None
            for el in root.iter():
                t = el.tag
                local = t.rsplit('}', 1)[-1] if '}' in t else t
                if local == 'Device':
                    device = el
                    break
            if device is not None:
                mfr = device.get('manufacturer', '')
                model = device.get('modelName', '')
                # NonRealTimeMeta root + Sony manufacturer + a model name is the
                # genuine signal — regardless of the namespace URI.
                if mfr.lower() == 'sony' and model:
                    return self._normalize_sony_model(model)
        except Exception:
            pass
        return None

    def _normalize_sony_model(self, raw: str) -> Optional[str]:
        """Map a Sony XML modelName / systemKind (which may carry a firmware
        suffix like 'ILME-FX6V ver.5.020', or be a bare firmware version like
        ' ver.9.990' on Venice 2 MEDIAPRO.xml) to a clean MODEL_MAP label."""
        s = (raw or "").strip()
        if not s:
            return None
        # Strip trailing firmware version (' ver.5.020', 'Ver.1.00')
        base = re.sub(r'\s+ver\.?\s*[\d.]+.*$', '', s, flags=re.IGNORECASE).strip()
        if not base or re.match(r'^ver\.?\s*[\d.]+$', base, re.IGNORECASE):
            return None
        if base in self.MODEL_MAP:
            return self.MODEL_MAP[base]
        upper = base.upper()
        for keyword, label in _sorted_model_map(self.MODEL_MAP):
            if _model_key_in(keyword.upper(), upper):
                return label
        return base

    def _detect_model_from_mediapro(self, mp4_path: str) -> Optional[str]:
        """Read Sony camera model from MEDIAPRO.XML in M4ROOT directory."""
        clip_dir = Path(mp4_path).parent
        mediapro = clip_dir.parent / "MEDIAPRO.XML"
        if not mediapro.exists():
            mediapro = clip_dir.parent / "mediapro.xml"
        if not mediapro.exists():
            mediapro = clip_dir.parent.parent / "M4ROOT" / "MEDIAPRO.XML"
        if not mediapro.exists():
            return None
        is_sony, model = self._parse_sony_mediapro(mediapro)
        return model if is_sony else None

    def _find_sony_mediapro(self, file_path: Path, context: dict) -> Tuple[bool, Optional[str]]:
        """Find a Sony MEDIAPRO.XML near a clip and confirm it parses as a Sony
        media profile (finding #57).

        Searches the clip's own folder and a small bound of ancestors for a
        MEDIAPRO.XML (case-insensitive). DITs that strip the /M4ROOT//XDROOT/
        path markers commonly leave MEDIAPRO.XML at the card root, so without
        this an XDROOT-origin clip would surface NO Sony evidence and be
        silently dropped from the scan.

        Returns (is_sony_mediapro, model):
          - is_sony_mediapro: True only when the XML positively parses as a Sony
            media profile (Sony mediaprofile schema / <System> element) — same
            discipline as the clip-XML hijack guard, so a non-Sony MXF that
            happens to sit near an unrelated XML is NOT claimed as Sony.
          - model: friendly label if systemKind resolves, else None.

        Cached per folder via the shared 'sony_mediapro_cache' context dict.
        """
        folder_key = str(file_path.parent)
        cache = context.setdefault('sony_mediapro_cache', {})
        if folder_key in cache:
            return cache[folder_key]

        result = (False, None)
        search_dir = file_path.parent
        # Clip folder + up to 3 ancestors (covers stripped XDROOT/M4ROOT layouts
        # where MEDIAPRO.XML lives at the card root, without scanning the whole
        # volume).
        for _ in range(4):
            if search_dir is None:
                break
            mediapro = None
            try:
                for f in search_dir.iterdir():
                    if f.is_file() and f.name.lower() == 'mediapro.xml':
                        mediapro = f
                        break
            except OSError:
                pass
            if mediapro is not None:
                is_sony, model = self._parse_sony_mediapro(mediapro)
                if is_sony:
                    result = (True, model)
                    break
            parent = search_dir.parent
            if parent == search_dir:
                break
            search_dir = parent

        cache[folder_key] = result
        return result

    def _parse_sony_mediapro(self, mediapro: Path) -> Tuple[bool, Optional[str]]:
        """Parse a MEDIAPRO.XML and confirm it is a Sony media profile.

        Returns (is_sony_mediapro, model). The document is accepted as Sony only
        when its root is a Sony <mediaprofile> (namespace contains sony /
        mediaprofile) OR it contains a <System systemKind=...> element — the
        positive Sony signal — to avoid claiming Sony for an unrelated XML.
        """
        try:
            import xml.etree.ElementTree as ET
            tree = ET.parse(str(mediapro))
            root = tree.getroot()

            root_tag = root.tag
            root_local = root_tag.rsplit('}', 1)[-1] if '}' in root_tag else root_tag
            root_ns = ''
            if root_tag.startswith('{'):
                root_ns = root_tag[1:root_tag.index('}')]
            root_is_mediaprofile = (
                root_local.lower() == 'mediaprofile'
                or 'mediaprofile' in root_ns.lower()
                or 'xmlns.sony.net' in root_ns.lower()
            )

            # Find the <System> element (namespace-agnostic).
            sys_el = None
            for el in root.iter():
                t = el.tag
                local = t.rsplit('}', 1)[-1] if '}' in t else t
                if local == 'System':
                    sys_el = el
                    break

            if not root_is_mediaprofile and sys_el is None:
                return (False, None)

            model = None
            if sys_el is not None:
                kind = sys_el.get('systemKind', '')
                if kind:
                    model = self._normalize_sony_model(kind)
            return (True, model)
        except Exception:
            return (False, None)

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if cam_type != "Sony" and cam_type not in self.MODEL_MAP.values():
            return False
        return self._apply_resolve_model_evidence(
            camera_str, result,
            ecosystem="Sony",
            model_map=self.MODEL_MAP,
            generic_labels=("Sony",),
        )


# ============================================================================
# ARRI DETECTOR
# ============================================================================

class ARRIDetector(BaseDetector):
    """
    Detects ARRI cameras. .ari is definitive. .mxf/.mov requires
    cinema naming pattern + ALE sidecar evidence.
    """

    # ARRI Camera_model → friendly label mapping
    # Ordered longest-first to prevent substring shadowing
    MODEL_MAP = {
        "ALEXA Mini LF": "Alexa Mini LF",
        "ALEXA Mini": "Alexa Mini",
        "ALEXA SXT W": "Alexa SXT W",
        "ALEXA SXT": "Alexa SXT",
        "ALEXA 35": "Alexa 35",
        "ALEXA LF": "Alexa LF",
        "ALEXA65": "Alexa 65",
        "ALEXA": "Alexa",
        "AMIRA": "Amira",
        "ARRICAM": "Arricam",
        "ARRIFLEX": "Arriflex",
    }

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        ext = file_path.suffix.lower()
        evidence = []

        # --- ARRIRAW: definitive ---
        if ext == '.ari':
            evidence.append(DetectionEvidence(
                method="extension",
                source=".ari",
                confidence="definitive",
                camera_type="ARRI",
            ))
            # Try ALE for model
            model = self._detect_model_from_ale(str(file_path), context)
            if model:
                evidence.append(DetectionEvidence(
                    method="sidecar",
                    source=f"ALE: Camera_model={model}",
                    confidence="definitive",
                    camera_type="ARRI",
                    camera_label=model,
                ))
            return evidence

        # --- MXF/MOV with cinema naming pattern ---
        if ext not in ('.mxf', '.mov'):
            return []

        # Check for cinema clip naming (A001C001...)
        if not CLIP_CARD_PATTERN.match(file_path.stem):
            return []

        # Reject if filename has _CANON marker
        if '_CANON' in file_path.name.upper():
            return []

        # Gather positive ARRI signals. Cinema naming alone is SHARED with
        # Canon/Sony and must never confidently win (findings #2, #5, #8). A
        # confident ARRI claim requires either:
        #   - an ALE that yields an ARRI Camera_model for THIS clip, or
        #   - ALEXA/AMIRA model bytes in the file header.
        ale_dir_cache = context.get('ale_dir_cache', {})
        clip_dir = file_path.parent
        has_ale = self._check_for_ale_cached(clip_dir, ale_dir_cache)
        if not has_ale and clip_dir.parent != clip_dir:
            has_ale = self._check_for_ale_cached(clip_dir.parent, ale_dir_cache)
        context['ale_dir_cache'] = ale_dir_cache

        ale_model = self._detect_model_from_ale(str(file_path), context) if has_ale else None
        header_model, header_trustworthy = self._detect_model_from_file_header(
            str(file_path), context)

        # --- Positive ARRI signal: ALE Camera_model for this clip ---
        if ale_model:
            evidence.append(DetectionEvidence(
                method="sidecar",
                source=f"ALE: Camera_model={ale_model}",
                confidence="definitive",
                camera_type="ARRI",
                camera_label=ale_model,
            ))
            return evidence

        # --- Positive ARRI signal: trustworthy ALEXA/AMIRA header bytes ---
        # A model keyword is trusted at STRONG only when it is a genuine ARRI
        # signal (ARRI maker anchor present, or a clean model value). Otherwise
        # the 'ALEXA'/'AMIRA' run could be a look/LUT name embedded in a graded
        # Sony/BMD file (HOLE 1), so we must NOT confidently win — emit a model-
        # less 'inferred' ARRI so it routes to review (or becomes conflicting if
        # Sony/BMD evidence is present), never a confident Videos/Alexa_* move.
        if header_model and header_trustworthy:
            evidence.append(DetectionEvidence(
                method="header_bytes",
                source=f"header: {header_model} (trustworthy ARRI signal)",
                confidence="strong",
                camera_type="ARRI",
                camera_label=header_model,
            ))
            return evidence

        if header_model and not header_trustworthy:
            evidence.append(DetectionEvidence(
                method="header_bytes",
                source=f"header model keyword '{header_model}' in look/LUT context "
                       "(not a trustworthy ARRI signal)",
                confidence="inferred",
                camera_type="ARRI",
            ))
            return evidence

        # --- No positive ARRI signal. ---
        # Bare ALE present but no ARRI model + no header hit: the ALE is not a
        # reliable ARRI signal on its own (finding #2). Emit at most a weak,
        # ecosystem-only candidate so that — absent corroborating evidence —
        # the result is generic/low-confidence and the safety gate routes it to
        # review, rather than a confident ARRI claim that silently wins.
        if has_ale:
            evidence.append(DetectionEvidence(
                method="sidecar",
                source="ALE file present (no ARRI Camera_model for this clip)",
                confidence="inferred",
                camera_type="ARRI",
            ))
            return evidence

        # No ALE, no header model — cinema naming only. This is shared naming
        # (Canon/Sony/ARRI). Emit a low-confidence ARRI candidate so the clip is
        # always SURFACED (never dropped — finding #3 for .mov) but cannot
        # confidently win against Canon/Sony header/path evidence (findings #5,
        # #8). The gate will route a sole-inferred-ARRI card to review.
        evidence.append(DetectionEvidence(
            method="naming_pattern",
            source=f"cinema_clip_pattern + {ext} (no ALE, no ARRI header)",
            confidence="inferred",
            camera_type="ARRI",
        ))
        return evidence

    # Literal ARRI brand-anchor byte runs that prove the file came from an ARRI
    # body (as opposed to a graded Sony/BMD file that merely embeds an "ALEXA"
    # look/LUT name). Mirrors Canon's anchored _probe_canon_mxf_header
    # discipline (HOLE 1). 'ALEXA'/'AMIRA' are model keywords, NOT brand
    # anchors, precisely because look names contain them.
    _ARRI_BRAND_ANCHORS = (
        "ARRIRAW",
        "com.arri",
        "ARRI Meta",
        "ARRI MXF",
        "uddc",          # ARRI QuickTime user-data maker atom
        "ARRI ",         # 'ARRI ' with trailing space (maker string, not 'ALEXA')
    )

    # Look / LUT / colour-grade context that marks an ALEXA/AMIRA byte run as a
    # LOOK NAME embedded in a graded NON-ARRI file (e.g. "ALEXA 35 EMULATION",
    # an ASC-CDL note, a colour-science comment) rather than a genuine ARRI
    # camera model value (HOLE 1). When present near the keyword, the model
    # match is NOT trustworthy and must be downgraded.
    _LOOK_CONTEXT_RE = re.compile(
        r'EMULAT|\bLUT\b|\bLOOK\b|ASC[ \-]?CDL|\bCDL\b|REC\.?\s?709|'
        r'\bGRADE\b|COLOR ?SCIENCE|COLOUR ?SCIENCE|TONE ?MAP|\bGAMUT\b',
        re.IGNORECASE,
    )

    # Every ARRIDetector.MODEL_MAP key contains one of these (checked by
    # test_engine_v2), so a header without any of them can't name a model.
    _MODEL_TRIGGER_TOKENS = ("ALEXA", "AMIRA", "ARRI")

    def _detect_model_from_file_header(
        self, file_path: str, context: dict
    ) -> Tuple[Optional[str], bool]:
        """Scan first 512 KB of a file for ARRI model strings, returning whether
        the match is a TRUSTWORTHY positive ARRI signal.

        Returns (model, trustworthy):
          - model: friendly label from MODEL_MAP if an ALEXA/AMIRA keyword is
            present, else None.
          - trustworthy: True only when a literal ARRI maker anchor is present
            (ARRIRAW / com.arri / 'ARRI ' maker string / ARRI MXF / uddc). A
            bare 'ALEXA 35' byte run with no ARRI maker bytes — e.g. a look name
            in a graded Sony/BMD file ("ALEXA 35 EMULATION") — sets model but
            trustworthy=False (HOLE 1) so it is downgraded to inferred (routed to
            review) rather than winning as a confident ARRI move.

        Cached per folder — all clips on a card come from the same body. Only a
        result that actually resolved a model short-circuits (finding #58): a
        prior miss ((None, False)) does not poison a sibling clip whose own
        first 512 KB may carry the ARRI model/maker bytes.
        """
        folder_key = str(Path(file_path).parent)
        cache = context.setdefault('arri_header_cache', {})
        cached = cache.get(folder_key)
        if cached and cached[0]:
            return cached

        try:
            data = _read_file_head(file_path, 524288, context)
        except Exception:
            cache[folder_key] = (None, False)
            return (None, False)

        # Every MODEL_MAP key contains ALEXA, AMIRA or ARRI, and without a
        # model keyword the result is (None, False) whatever else the header
        # holds, so a head with none of those tokens in any decoding can skip
        # the three decodes.
        if not _head_may_contain(data, self._MODEL_TRIGGER_TOKENS):
            result = (None, False)
            cache[folder_key] = result
            return result

        models_sorted = _sorted_model_map(self.MODEL_MAP)
        texts = [
            data.decode('ascii', errors='ignore'),
            data.decode('utf-16-be', errors='ignore'),
            data.decode('utf-16-le', errors='ignore'),
        ]

        has_brand_anchor = any(
            anchor in text for text in texts for anchor in self._ARRI_BRAND_ANCHORS
        )

        model = None
        for text in texts:
            for keyword, label in models_sorted:
                if keyword in text:
                    model = label
                    break
            if model:
                break

        # A model keyword is a trustworthy ARRI signal ONLY when a literal ARRI
        # maker anchor is present in the header. A bare model byte run with no
        # ARRI maker bytes is indistinguishable from a look/LUT name embedded in
        # a graded non-ARRI file (e.g. "ALEXA 35 EMULATION", an ASC-CDL note), so
        # it is downgraded to 'inferred' and routed to review rather than winning
        # as a confident ARRI move (HOLE 1). has_look_context is retained for
        # diagnostics only.
        trustworthy = bool(model) and has_brand_anchor
        if model:
            # Diagnostics only — the regex over 1.5 MB of decoded text was the
            # scan's hottest line, so it only runs when there is a model to log.
            has_look_context = any(self._LOOK_CONTEXT_RE.search(text) for text in texts)
            log.info(
                f"ARRI header detection: '{model}' "
                f"(brand_anchor={has_brand_anchor}, look_context={has_look_context}, "
                f"trustworthy={trustworthy}) from {file_path}"
            )

        result = (model, trustworthy)
        cache[folder_key] = result
        return result

    def _check_for_ale_cached(self, directory: Path, cache: dict) -> bool:
        """Check if a directory contains .ale files, with caching."""
        key = str(directory)
        if key not in cache:
            try:
                cache[key] = any(
                    f.suffix.lower() == '.ale' for f in directory.iterdir() if f.is_file()
                )
            except OSError:
                cache[key] = False
        return cache[key]

    def _detect_model_from_ale(self, clip_path: str, context: dict) -> Optional[str]:
        """Resolve THIS clip's ARRI Camera_model from an ALE sidecar.

        Per-clip matching (finding #4): consolidated ALEs cover multiple bodies,
        so we parse a {clip_name -> Camera_model} map per ALE file and look up
        THIS clip by its basename (stem). Falls back across ALL .ale files in
        the clip dir and its parent — a column-less / clip-less ALE does NOT
        block a valid ALE elsewhere (finding #54). Returns the model for this
        clip, or None (ecosystem-only) if no ALE references it.
        """
        clip_p = Path(clip_path)
        clip_dir = clip_p.parent
        clip_stem = clip_p.stem.lower()

        ale_files = []
        seen = set()
        for search_dir in [clip_dir, clip_dir.parent]:
            if str(search_dir) in seen:
                continue
            seen.add(str(search_dir))
            try:
                for f in sorted(search_dir.iterdir()):
                    if f.is_file() and f.suffix.lower() == '.ale':
                        ale_files.append(f)
            except OSError:
                continue

        if not ale_files:
            return None

        # Try each ALE; the first that actually references this clip wins.
        # If none reference the clip by name, fall back to any ALE that yields
        # a single distinct model (a single-body ALE) so legitimate one-camera
        # cards still resolve a model.
        single_model_fallback: Optional[str] = None
        for ale_file in ale_files:
            clip_map = self._parse_ale_clip_models(str(ale_file), context)
            if not clip_map:
                continue
            # 1. EXACT stem match (case-insensitive — keys are lowercased).
            if clip_stem in clip_map:
                model = clip_map[clip_stem]
                if model:
                    return model
            # 2. Boundary-anchored prefix match: ALE 'Name' rows carry the
            # reel+clip ID (e.g. 'A001C001') while the filename adds a date/take
            # suffix ('A001C001_240612_R1XY'). Match only when the row name is a
            # prefix of the clip stem AT A SEGMENT BOUNDARY (next char is a '_'
            # or '.'). This keeps the legitimate per-clip match while rejecting
            # the unsafe bleed the audit names (LOW-2 / finding #4): a SHORTER
            # clip stem like 'a001c00' must NOT match row 'a001c001', and
            # 'a001c001...' must NOT match a different row 'a001c002'.
            matched_model = None
            ambiguous = False
            for name, model in clip_map.items():
                if not model:
                    continue
                if clip_stem.startswith(name) and \
                        len(clip_stem) > len(name) and \
                        clip_stem[len(name)] in ('_', '.', '-'):
                    if matched_model is None:
                        matched_model = model
                    elif matched_model != model:
                        ambiguous = True
            if matched_model is not None and not ambiguous:
                return matched_model
            # 3. Track a single-distinct-model ALE as a last-resort fallback for
            # a clip not named in any ALE (a one-body card whose clip names don't
            # appear as ALE rows).
            distinct = {m for m in clip_map.values() if m}
            if len(distinct) == 1 and single_model_fallback is None:
                single_model_fallback = next(iter(distinct))

        return single_model_fallback

    def _parse_ale_clip_models(self, ale_path: str, context: dict) -> Dict[str, Optional[str]]:
        """Parse an ALE into a {clip_name_lower -> friendly_model} map.

        Cached per ALE file path. A column-less ALE caches an EMPTY map (not a
        poisoning None) so it is skipped without masking other ALEs (finding
        #54). Clip names come from the 'Name' (or 'Clip') column.
        """
        cache = context.setdefault('ale_clip_cache', {})
        if ale_path in cache:
            return cache[ale_path]

        clip_map: Dict[str, Optional[str]] = {}
        try:
            with open(ale_path, 'r', encoding='utf-8', errors='ignore') as f:
                lines = f.readlines()

            in_column = False
            in_data = False
            model_idx = -1
            name_idx = -1
            for line in lines:
                line = line.rstrip('\n').rstrip('\r')
                stripped = line.strip()
                if stripped == 'Column':
                    in_column = True
                    continue
                if in_column:
                    cols = line.split('\t')
                    cols = [c.strip() for c in cols]
                    try:
                        model_idx = cols.index('Camera_model')
                    except ValueError:
                        model_idx = -1
                    for name_col in ('Name', 'Clip', 'clip', 'name'):
                        if name_col in cols:
                            name_idx = cols.index(name_col)
                            break
                    in_column = False
                    # No Camera_model column → empty map (skip, don't poison).
                    if model_idx < 0:
                        cache[ale_path] = {}
                        return {}
                    continue
                if stripped == 'Data':
                    in_data = True
                    continue
                if in_data and model_idx >= 0:
                    fields = line.split('\t')
                    if len(fields) > model_idx:
                        raw_model = fields[model_idx].strip()
                        model = self.MODEL_MAP.get(raw_model, raw_model) if raw_model else None
                        key = None
                        if name_idx >= 0 and len(fields) > name_idx:
                            key = fields[name_idx].strip()
                        if key:
                            # Index by both full name and extension-stripped stem.
                            clip_map[key.lower()] = model
                            stem = os.path.splitext(key)[0].strip().lower()
                            if stem and stem != key.lower():
                                clip_map.setdefault(stem, model)
        except Exception:
            clip_map = {}

        cache[ale_path] = clip_map
        return clip_map

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if cam_type != "ARRI" and cam_type not in self.MODEL_MAP.values():
            return False
        return self._apply_resolve_model_evidence(
            camera_str, result,
            ecosystem="ARRI",
            model_map=self.MODEL_MAP,
            generic_labels=("ARRI",),
        )


# ============================================================================
# APPLE (iPhone / iPad) DETECTOR — "cardless" phone footage
# ============================================================================
#
# Phone clips usually arrive without any card structure: AirDropped, pulled
# with Image Capture, or exported from Photos straight into a plain folder.
# There is no DCIM/, no reel naming, nothing structural to key on. The one
# durable signal is INSIDE the file: the iOS Camera app writes a QuickTime
# ``moov/meta`` atom whose ``keys``/``ilst`` tables carry
#   com.apple.quicktime.make     = "Apple"
#   com.apple.quicktime.model    = "iPhone 15 Pro"   (etc.)
#   com.apple.quicktime.software = "17.4"
# Those survive every lossless transfer (AirDrop, Image Capture, Photos
# "Export Unmodified Original", iCloud, Dropbox) and are stripped only by a
# re-encode — which is exactly the fail-safe boundary we want: a re-encoded
# phone clip has no evidence and stays UNCLAIMED rather than guessed (bare
# .mov/.mp4 files are never assumed to be camera media).
#
# The reader walks the atom tree with a handful of 8–16 byte seeks (top-level
# atoms → moov children → the few-KB ``meta`` atom) instead of slurping a
# multi-MB head/tail, so it stays cheap on slow DIT shuttle drives and on the
# Canon/Sony/ARRI MP4/MOV clips it is run against for nothing (finding #53).

_QT_MAX_TOP_ATOMS = 256
_QT_MAX_CHILD_ATOMS = 256
_QT_MAX_KEYS = 512
_QT_META_READ_CAP = 2 * 1024 * 1024   # a real meta atom is a few KB

_QT_KEY_MAKE = "com.apple.quicktime.make"
_QT_KEY_MODEL = "com.apple.quicktime.model"
_QT_KEY_SOFTWARE = "com.apple.quicktime.software"
_QT_KEY_CREATIONDATE = "com.apple.quicktime.creationdate"
# Written by third-party capture apps on iOS (Blackmagic Camera, FiLMiC...)
# instead of / alongside the Camera app's make key.
_QT_KEY_PROAPPS_MANUFACTURER = "com.apple.proapps.manufacturer"

# Device family anywhere in the model string, as a whole word. The Camera app
# writes "iPhone 15 Pro"; the Blackmagic Camera app writes
# "Apple iPhone 18 Pro Max 24mm" (make-prefixed, lens-suffixed) — both are
# the same iPhone family for routing purposes.
_APPLE_FAMILY_RE = re.compile(r"\b(iphone|ipad)\b", re.IGNORECASE)
_APPLE_FAMILY_LABELS = {"iphone": "iPhone", "ipad": "iPad"}


def _qt_be32(b: bytes) -> int:
    return struct.unpack(">I", b)[0]


def _qt_atom_header_from_bytes(buf: bytes, off: int, end: int) -> Optional[Tuple[bytes, int, int]]:
    """Decode the atom header at ``buf[off]``: (type, header_len, size).

    Handles the 64-bit ``largesize`` form (size == 1) and the "to end of
    parent" form (size == 0). A size that overruns ``end`` is clamped; a size
    smaller than its own header is malformed → None.
    """
    if off + 8 > end:
        return None
    size = _qt_be32(buf[off:off + 4])
    atype = buf[off + 4:off + 8]
    hlen = 8
    if size == 1:
        if off + 16 > end:
            return None
        size = struct.unpack(">Q", buf[off + 8:off + 16])[0]
        hlen = 16
    elif size == 0:
        size = end - off
    if size < hlen:
        return None
    return atype, hlen, min(size, end - off)


def _qt_iter_atoms_bytes(buf: bytes, start: int, end: int, limit: int):
    """Yield (type, offset, header_len, size) for sibling atoms in ``buf``."""
    off, n = start, 0
    while off + 8 <= end and n < limit:
        hdr = _qt_atom_header_from_bytes(buf, off, end)
        if hdr is None:
            return
        atype, hlen, size = hdr
        yield atype, off, hlen, size
        off += size
        n += 1


def _qt_iter_atoms_file(f, start: int, end: int, limit: int):
    """Yield (type, offset, header_len, size) for sibling atoms on disk,
    reading only each 8/16-byte header and SEEKING past the payload."""
    off, n = start, 0
    while off + 8 <= end and n < limit:
        f.seek(off)
        hdr = f.read(16)
        if len(hdr) < 8:
            return
        parsed = _qt_atom_header_from_bytes(hdr, 0, min(len(hdr), end - off))
        if parsed is None:
            return
        atype, hlen, size = parsed
        # Re-clamp against the real parent end (the header-only buffer above
        # clamped against its own 16-byte window).
        size = _qt_be32(hdr[:4])
        if size == 1:
            size = struct.unpack(">Q", hdr[8:16])[0]
        elif size == 0:
            size = end - off
        if size < hlen:
            return
        size = min(size, end - off)
        yield atype, off, hlen, size
        off += size
        n += 1


def _qt_find_child_file(f, start: int, end: int, wanted: bytes) -> Optional[Tuple[int, int, int]]:
    for atype, off, hlen, size in _qt_iter_atoms_file(f, start, end, _QT_MAX_CHILD_ATOMS):
        if atype == wanted:
            return off, hlen, size
    return None


def _qt_parse_keys(buf: bytes) -> List[str]:
    """``keys`` atom → ordered key names (1-based indices in ``ilst``)."""
    if len(buf) < 8:
        return []
    count = min(_qt_be32(buf[4:8]), _QT_MAX_KEYS)
    names: List[str] = []
    off = 8
    while off + 8 <= len(buf) and len(names) < count:
        size = _qt_be32(buf[off:off + 4])
        if size < 8 or off + size > len(buf):
            break
        # buf[off+4:off+8] is the namespace (b'mdta' for reverse-DNS keys).
        names.append(buf[off + 8:off + size].decode("utf-8", errors="replace"))
        off += size
    return names


def _qt_parse_ilst(buf: bytes, names: List[str]) -> Dict[str, str]:
    """``ilst`` atom → {key_name: utf-8 value} for text-typed entries only."""
    out: Dict[str, str] = {}
    for idx_bytes, off, hlen, size in _qt_iter_atoms_bytes(buf, 0, len(buf), _QT_MAX_KEYS):
        # In a keys-style ilst the "type" field is the 1-based key index.
        idx = _qt_be32(idx_bytes)
        if idx < 1 or idx > len(names):
            continue
        for dtype, doff, dhlen, dsize in _qt_iter_atoms_bytes(buf, off + hlen, off + size, 8):
            if dtype != b"data" or dsize < dhlen + 8:
                continue
            type_indicator = _qt_be32(buf[doff + dhlen:doff + dhlen + 4])
            payload = buf[doff + dhlen + 8:doff + dsize]
            if type_indicator == 1:  # UTF-8 text
                out[names[idx - 1]] = payload.decode("utf-8", errors="replace").strip("\x00").strip()
            break
    return out


def _qt_parse_meta_body(body: bytes) -> Optional[Dict[str, str]]:
    """Parse a ``meta`` atom payload. Apple's QTFF ``moov/meta`` has NO
    version/flags; the ISO-BMFF flavour is a FullBox with 4 leading bytes.
    Try both layouts and accept the first that yields keys + values."""
    for skip in (0, 4):
        keys = ilst = None
        for atype, off, hlen, size in _qt_iter_atoms_bytes(body, skip, len(body), 64):
            if atype == b"keys":
                keys = body[off + hlen:off + size]
            elif atype == b"ilst":
                ilst = body[off + hlen:off + size]
        if keys is not None and ilst is not None:
            names = _qt_parse_keys(keys)
            if names:
                values = _qt_parse_ilst(ilst, names)
                if values:
                    return values
    return None


def _qt_locate_moov(f, file_path: str, file_size: int,
                    moov_cache: Optional[dict]) -> Optional[Tuple[int, int, int]]:
    """(offset, header_len, size) of the top-level ``moov`` atom, or None.

    ``moov_cache`` (the scan context's 'qt_moov_cache') remembers the answer
    per path + file size, so the keys reader and the brand reader walk the
    top-level atoms of a file once between them."""
    if moov_cache is not None:
        hit = moov_cache.get(file_path)
        if hit is not None and hit[0] == file_size:
            return hit[1]
    moov = None
    for atype, off, hlen, size in _qt_iter_atoms_file(f, 0, file_size, _QT_MAX_TOP_ATOMS):
        if atype == b"moov":
            moov = (off, hlen, size)
            break
    if moov_cache is not None:
        moov_cache[file_path] = (file_size, moov)
    return moov


def _parse_quicktime_keys(file_path: str,
                          moov_cache: Optional[dict] = None) -> Optional[Dict[str, str]]:
    """Return the ``com.apple.quicktime.*`` keys/values of a QuickTime/MP4
    file, or None when the file carries none (or is not an atom-structured
    file at all). Cheap: a handful of header reads plus the small meta atom."""
    file_size = os.path.getsize(file_path)
    if file_size < 16:
        return None
    with open(file_path, "rb") as f:
        moov = _qt_locate_moov(f, file_path, file_size, moov_cache)
        if moov is None:
            return None
        moff, mhlen, msize = moov
        meta = _qt_find_child_file(f, moff + mhlen, moff + msize, b"meta")
        if meta is None:
            # Some writers nest the keys-style meta under udta.
            udta = _qt_find_child_file(f, moff + mhlen, moff + msize, b"udta")
            if udta is not None:
                meta = _qt_find_child_file(f, udta[0] + udta[1], udta[0] + udta[2], b"meta")
        if meta is None:
            return None
        off, hlen, size = meta
        f.seek(off + hlen)
        body = f.read(min(size - hlen, _QT_META_READ_CAP))
    return _qt_parse_meta_body(body)


def _read_quicktime_keys_metadata(file_path: str, context: dict) -> Optional[Dict[str, str]]:
    """Cached, exception-safe wrapper around _parse_quicktime_keys. Any
    malformed/truncated file simply yields None (no evidence), never an
    exception out of the scan."""
    cache = context.setdefault("qt_keys_cache", {})
    if file_path in cache:
        return cache[file_path]
    try:
        result = _parse_quicktime_keys(
            file_path, context.setdefault("qt_moov_cache", {}))
    except (OSError, IOError, ValueError, struct.error):
        result = None
    cache[file_path] = result
    return result


def _apple_device_from_keys(meta: Optional[Dict[str, str]]) -> Optional[Tuple[str, str, str, str]]:
    """Interpret parsed QuickTime keys as an Apple device recording.

    Returns (label, make, model, software) — label is "iPhone" / "iPad" when
    the model names a device family, else the generic "Apple" token — or None
    when the keys do not describe an Apple device at all.

    Apple-ness is established by ANY of: ``com.apple.quicktime.make`` ==
    "Apple" (Camera app), ``com.apple.proapps.manufacturer`` starting with
    "Apple" (third-party capture apps such as Blackmagic Camera, which omit
    the make key), or a device-family word in the model string.
    """
    if not meta:
        return None
    make = (meta.get(_QT_KEY_MAKE) or "").strip()
    manufacturer = (meta.get(_QT_KEY_PROAPPS_MANUFACTURER) or "").strip()
    model = (meta.get(_QT_KEY_MODEL) or "").strip()
    software = (meta.get(_QT_KEY_SOFTWARE) or "").strip()
    m = _APPLE_FAMILY_RE.search(model)
    family = _APPLE_FAMILY_LABELS[m.group(1).lower()] if m else None
    apple_make = (make.lower() == "apple"
                  or manufacturer.lower().startswith("apple"))
    if not apple_make and family is None:
        return None
    return (family or "Apple", make or manufacturer, model, software)


def _is_apple_device_file(file_path: str, context: dict) -> bool:
    """Cheap, cached: does this .mov/.mp4 carry Apple-device QuickTime keys?
    Used by other MOV detectors (Blackmagic) to stand down on phone clips —
    e.g. the Blackmagic Camera iOS app stamps ``com.blackmagic-design.*`` keys
    (and the ``blackmagic-design`` marker) into iPhone recordings, which must
    route as iPhone footage, not as a Blackmagic camera."""
    return _apple_device_from_keys(
        _read_quicktime_keys_metadata(file_path, context)) is not None


class AppleDetector(BaseDetector):
    """Detects iPhone / iPad recordings via the QuickTime ``keys`` metadata
    the iOS Camera app embeds (see the section comment above).

    Ecosystem ``camera_type`` is "Apple". The label is the device FAMILY
    ("iPhone" / "iPad") because that is what the folder convention and the
    proxy routing (``iPhone_Proxy`` beside the source folder) want — the exact
    model stays in the evidence source string. An Apple file whose model is
    neither family (a Mac screen recording, an unknown device) gets the bare
    "Apple" token, which GENERIC_ECOSYSTEM_LABELS routes to user review.
    """

    # Device family prefixes → label (ordered longest-first by convention).
    MODEL_MAP = {
        "iPhone": "iPhone",
        "iPad": "iPad",
    }

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        ext = file_path.suffix.lower()
        if ext not in (".mov", ".mp4"):
            return []
        device = _apple_device_from_keys(
            _read_quicktime_keys_metadata(str(file_path), context))
        if device is None:
            return []  # no keys, or keys that are not an Apple device
        label, make, model, software = device
        source = f"QuickTime keys make={make or '?'} model={model or '?'}"
        if software:
            source += f" software={software}"
        return [DetectionEvidence(
            method="header_bytes",
            source=source,
            confidence="strong",
            camera_type="Apple",
            camera_label=label,
        )]

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        # Resolve's "Camera Type" for phone clips is empty or the raw model
        # string; the family label from the file is already the label we
        # route on, so never let a raw string replace it.
        return False


# ============================================================================
# QUICKTIME BRAND TEXT (DJI / Panasonic / GoPro / Nikon / Atomos)
# ============================================================================
# Most non-cinema bodies stamp their make/model into the QuickTime/MP4 header
# rather than into a card structure or sidecar: DJI and GoPro in ``udta``
# atoms (GoPro also names its track handlers "GoPro AVC"/"GoPro MET" and writes
# a ``FIRM`` firmware atom), LUMIX in a ``PANA`` udta atom, Nikon in ``NCDT``,
# Atomos recorders in udta/meta text. One cached read collects the text of
# ``moov/udta``, ``moov/meta``, every track's ``udta`` and handler name — a
# few header seeks plus a capped read of each small atom, never ``mdat`` and
# never the sample tables (whose random bytes could otherwise fake a marker).
#
# Fail-safe stance, same as AppleDetector: a brand marker gives STRONG
# ecosystem evidence; a model only when a model string is actually present.
# A brand without a model keeps the bare ecosystem label, which
# GENERIC_ECOSYSTEM_LABELS routes to user review. A filename pattern alone is
# only INFERRED (also review). Every header detector stands down on an Apple
# device file so a phone clip is never claimed as a drone/action camera.

_QT_BRAND_ATOM_CAP = 256 * 1024
_QT_BRAND_TEXT_CTRL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]+')


# udta / ilst atoms that hold USER text (titles, comments, descriptions) or an
# editing app's XMP history, never what the camera wrote about itself. An NLE
# export whose XMP lists "DJI_0001.MP4" as a source, or a clip titled
# "Ninja Promo", must not read as a DJI / Atomos camera file.
_QT_BRAND_SKIP_ATOMS = frozenset({
    b"XMP_", b"\xa9nam", b"\xa9cmt", b"\xa9des", b"\xa9alb", b"\xa9ART",
    b"desc", b"\xa9inf", b"\xa9key", b"titl", b"auth", b"cprt", b"\xa9cpy",
    b"\xa9lyr", b"\xa9grp", b"\xa9wrt", b"ldes", b"\xa9dir", b"\xa9prd",
    # Embedded binary thumbnails / padding (Nikon NCDT/NCTH holds a ~1 MB JPEG
    # thumbnail whose random compressed bytes can contain 3-letter brand tokens
    # like 'DJI' and slows scanning over external drives).
    b"NCTH", b"thmb", b"THMB", b"jpeg", b"free", b"skip", b"wide", b"mdat",
})
# udta child atoms that are themselves atom containers we should descend into
# so skipped children (like Nikon's NCTH JPEG thumbnail inside NCDT) are left
# out while small header/tag children (NCHD, NCTG) are kept.
_QT_BRAND_CONTAINER_ATOMS = frozenset({b"NCDT"})
# moov/meta keys whose VALUES describe the device. Other values (title,
# description, comment, displayname...) are user text and are skipped; key
# NAMES are always kept (a writer's namespace, e.g. com.dji.*).
_QT_BRAND_META_VALUE_RE = re.compile(
    r'make|model|software|manufacturer|firmware|camera|device|encoder|recorder',
    re.IGNORECASE)
_QT_BRAND_META_SKIP_RE = re.compile(
    r'title|description|comment|album|artist|displayname|keywords|information'
    r'|copyright|author|director|producer|xmp',
    re.IGNORECASE)


def _brand_udta_chunks(body: bytes) -> List[bytes]:
    """Brand-relevant payloads of a udta body: every child atom except the
    user-text / XMP / thumbnail ones; nested ``meta`` and container atoms
    (like Nikon ``NCDT``) are descended into."""
    out: List[bytes] = []
    for ctype, coff, chlen, csize in _qt_iter_atoms_bytes(body, 0, len(body), 128):
        if ctype in _QT_BRAND_SKIP_ATOMS:
            continue
        payload = body[coff + chlen:coff + csize]
        if ctype == b"meta":
            out.extend(_brand_meta_chunks(payload))
        elif ctype in _QT_BRAND_CONTAINER_ATOMS:
            out.append(ctype)
            out.extend(_brand_udta_chunks(payload))
        else:
            out.append(ctype + b" " + payload)
    return out


def _brand_meta_chunks(body: bytes) -> List[bytes]:
    """Brand-relevant text of a ``meta`` atom (QTFF or ISO flavour): keys-style
    → all key names + values of device keys (make/model/software...);
    iTunes-style ilst → every entry except user-text atoms (©nam, desc...).
    Nothing when the layout isn't recognized (unclaimed → review)."""
    for skip in (0, 4):
        keys = ilst = None
        hdlr_name = b""
        for atype, off, hlen, size in _qt_iter_atoms_bytes(body, skip, len(body), 64):
            if atype == b"keys":
                keys = body[off + hlen:off + size]
            elif atype == b"ilst":
                ilst = body[off + hlen:off + size]
            elif atype == b"hdlr":
                hdlr_name = body[off + hlen + 24:off + size]
        if ilst is None:
            continue
        out: List[bytes] = [hdlr_name] if hdlr_name else []
        if keys is not None:
            names = _qt_parse_keys(keys)
            if not names:
                continue
            values = _qt_parse_ilst(ilst, names)
            for name in names:
                out.append(name.encode("utf-8", "replace"))
                if (name in values and _QT_BRAND_META_VALUE_RE.search(name)
                        and not _QT_BRAND_META_SKIP_RE.search(name)):
                    out.append(values[name].encode("utf-8", "replace"))
            return out
        for ctype, coff, chlen, csize in _qt_iter_atoms_bytes(ilst, 0, len(ilst), 128):
            if ctype in _QT_BRAND_SKIP_ATOMS:
                continue
            out.append(ilst[coff + chlen:coff + csize])
        return out
    return []


def _parse_quicktime_brand_info(file_path: str,
                                moov_cache: Optional[dict] = None) -> Optional[dict]:
    """{"text": str, "udta": {fourcc: bytes}} for a QuickTime/MP4 file, or
    None when it has no ``moov``. ``text`` is the latin-1 decoded camera
    text of udta/meta (user titles, comments and XMP left out, see
    _QT_BRAND_SKIP_ATOMS) + track handler names, with control bytes
    collapsed to spaces."""
    file_size = os.path.getsize(file_path)
    if file_size < 16:
        return None
    chunks: List[bytes] = []
    udta_children: Dict[str, bytes] = {}
    with open(file_path, "rb") as f:
        moov = _qt_locate_moov(f, file_path, file_size, moov_cache)
        if moov is None:
            return None
        moff, mhlen, msize = moov

        def _read_body(off, hlen, size, cap=_QT_BRAND_ATOM_CAP):
            f.seek(off + hlen)
            return f.read(max(0, min(size - hlen, cap)))

        def _read_udta_file(uoff, uhlen, usize, cap=64 * 1024):
            """Walk a udta atom's children by file seek so multi-MB embedded
            thumbnails (e.g. Nikon NCDT/NCTH) are skipped without reading them."""
            ustart, uend = uoff + uhlen, uoff + usize
            for ctype, coff, chlen, csize in _qt_iter_atoms_file(f, ustart, uend, 128):
                if ctype in _QT_BRAND_SKIP_ATOMS:
                    continue
                if ctype == b"meta":
                    chunks.extend(_brand_meta_chunks(_read_body(coff, chlen, csize, cap=cap)))
                elif ctype in _QT_BRAND_CONTAINER_ATOMS:
                    chunks.append(ctype)
                    sub_chunks: List[bytes] = []
                    for stype, soff, shlen, ssize in _qt_iter_atoms_file(
                            f, coff + chlen, coff + csize, 64):
                        if stype in _QT_BRAND_SKIP_ATOMS:
                            continue
                        spayload = _read_body(soff, shlen, ssize, cap=16 * 1024)
                        sub_chunks.append(stype + b" " + spayload)
                    chunks.extend(sub_chunks)
                    udta_children.setdefault(ctype.decode("latin-1"), b"\n".join(sub_chunks))
                else:
                    payload = _read_body(coff, chlen, csize, cap=min(cap, 32 * 1024))
                    chunks.append(ctype + b" " + payload)
                    udta_children.setdefault(ctype.decode("latin-1"), payload)

        for atype, off, hlen, size in _qt_iter_atoms_file(
                f, moff + mhlen, moff + msize, _QT_MAX_CHILD_ATOMS):
            if atype == b"udta":
                _read_udta_file(off, hlen, size)
            elif atype == b"meta":
                chunks.extend(_brand_meta_chunks(_read_body(off, hlen, size)))
            elif atype == b"trak":
                tstart, tend = off + hlen, off + size
                tudta = _qt_find_child_file(f, tstart, tend, b"udta")
                if tudta is not None:
                    chunks.extend(_brand_udta_chunks(_read_body(*tudta, cap=16 * 1024)))
                mdia = _qt_find_child_file(f, tstart, tend, b"mdia")
                if mdia is not None:
                    hdlr = _qt_find_child_file(f, mdia[0] + mdia[1], mdia[0] + mdia[2], b"hdlr")
                    if hdlr is not None:
                        hb = _read_body(*hdlr, cap=512)
                        # version/flags(4) predefined(4) type(4) reserved(12) name
                        chunks.append(hb[24:])
    text = _QT_BRAND_TEXT_CTRL.sub(" ", b"\n".join(chunks).decode("latin-1"))
    return {"text": text, "udta": udta_children}


def _read_quicktime_brand_info(file_path: str, context: dict) -> Optional[dict]:
    """Cached, exception-safe wrapper (never raises out of the scan)."""
    cache = context.setdefault("qt_brand_cache", {})
    if file_path in cache:
        return cache[file_path]
    try:
        result = _parse_quicktime_brand_info(
            file_path, context.setdefault("qt_moov_cache", {}))
    except (OSError, IOError, ValueError, struct.error):
        result = None
    cache[file_path] = result
    return result


def _brand_text(file_path: Path, context: dict) -> str:
    info = _read_quicktime_brand_info(str(file_path), context)
    return info["text"] if info else ""


def _match_model_map(text: str, model_map: dict) -> Optional[str]:
    """Longest-first, whole-model-number match of a MODEL_MAP key in text."""
    if not text:
        return None
    upper = re.sub(r'\s+', ' ', text.upper())
    for keyword, label in _sorted_model_map(model_map):
        if _model_key_in(re.sub(r'\s+', ' ', keyword.upper()), upper):
            return label
    return None


class _HeaderBrandDetector(BaseDetector):
    """Shared plumbing for the QuickTime-header brand detectors."""

    ECOSYSTEM = ""
    MODEL_MAP: Dict[str, str] = {}
    HEADER_EXTENSIONS = (".mov", ".mp4")

    def _standing_down(self, file_path: Path, context: dict) -> bool:
        return _is_apple_device_file(str(file_path), context)

    def _strong(self, source: str, label: Optional[str] = None,
                confidence: str = "strong", method: str = "header_bytes") -> DetectionEvidence:
        return DetectionEvidence(method=method, source=source, confidence=confidence,
                                 camera_type=self.ECOSYSTEM, camera_label=label)

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if cam_type != self.ECOSYSTEM and cam_type not in self.MODEL_MAP.values():
            return False
        return self._apply_resolve_model_evidence(
            camera_str, result, self.ECOSYSTEM, self.MODEL_MAP, (self.ECOSYSTEM,))


# ============================================================================
# DJI DETECTOR
# ============================================================================

class DJIDetector(_HeaderBrandDetector):
    """DJI drones, gimbals and action cameras (.MP4/.MOV).

    Strong: a DJI marker in the QuickTime udta/meta text. Inferred: only the
    ``DJI_0001`` / ``DJI_20240512143012_0001_D`` filename — upgraded to strong
    when a same-stem ``.SRT`` telemetry sidecar sits beside it."""

    ECOSYSTEM = "DJI"
    MODEL_MAP = {
        "Ronin 4D": "Ronin 4D",
        "Inspire 3": "Inspire 3",
        "Inspire 2": "Inspire 2",
        "Mavic 3 Pro": "Mavic 3 Pro",
        "Mavic 3 Classic": "Mavic 3 Classic",
        "Mavic 3 Cine": "Mavic 3 Cine",
        "Mavic 3": "Mavic 3",
        "Mavic 2 Pro": "Mavic 2 Pro",
        "Air 3S": "Air 3S",
        "Air 3": "Air 3",
        "Air 2S": "Air 2S",
        "Mini 4 Pro": "Mini 4 Pro",
        "Mini 3 Pro": "Mini 3 Pro",
        "Osmo Pocket 3": "Osmo Pocket 3",
        "Osmo Pocket": "Osmo Pocket",
        "Osmo Action 5 Pro": "Osmo Action 5 Pro",
        "Osmo Action 4": "Osmo Action 4",
        "Osmo Action": "Osmo Action",
        "Osmo 360": "Osmo 360",
        "Avata 2": "Avata 2",
        "Avata": "Avata",
    }
    _BRAND_RE = re.compile(
        r'(?<![A-Za-z])DJI(?![A-Za-z])|dji\.|Ronin[ -]?4D|Mavic|Osmo|Avata|Inspire \d')
    FILENAME_RE = re.compile(r'^DJI_(?:\d{4}|\d{14}_\d{4}(?:_[A-Z0-9]+)?)$', re.IGNORECASE)
    _SRT_TELEMETRY_RE = re.compile(r'FrameCnt|DiffTime|\[iso|latitude|rel_alt', re.IGNORECASE)

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        if file_path.suffix.lower() not in self.HEADER_EXTENSIONS:
            return []
        if self._standing_down(file_path, context):
            return []
        evidence: List[DetectionEvidence] = []
        text = _brand_text(file_path, context)
        m = self._BRAND_RE.search(text)
        if m:
            evidence.append(self._strong(f"QuickTime header marker '{m.group(0)}'"))
            model = _match_model_map(text, self.MODEL_MAP)
            if model:
                evidence.append(self._strong(f"QuickTime header model={model}", model))
        if self.FILENAME_RE.match(file_path.stem):
            if self._has_telemetry_srt(file_path):
                evidence.append(self._strong(
                    f"DJI filename + telemetry {file_path.stem}.SRT", method="sidecar"))
            else:
                evidence.append(self._strong(
                    f"DJI filename pattern ({file_path.name})",
                    confidence="inferred", method="naming_pattern"))
        return evidence

    def _has_telemetry_srt(self, file_path: Path) -> bool:
        for ext in (".SRT", ".srt"):
            srt = file_path.with_suffix(ext)
            try:
                if srt.is_file():
                    with open(srt, "r", encoding="utf-8", errors="ignore") as fh:
                        return bool(self._SRT_TELEMETRY_RE.search(fh.read(4096)))
            except OSError:
                return False
        return False


# ============================================================================
# PANASONIC DETECTOR
# ============================================================================

class PanasonicDetector(_HeaderBrandDetector):
    """Panasonic LUMIX / cinema bodies.

    - P2 card structure ``/CONTENTS/VIDEO/*.MXF`` (strong; model from the
      card's ``CONTENTS/CLIP/<clip>.XML`` when present).
    - LUMIX ``DCIM/100_PANA/`` folder (strong ecosystem, no model).
    - ``/PRIVATE/AVCHD/`` (inferred only: Sony and Canon write AVCHD too).
    - QuickTime/MP4 ``PANA`` udta atom or Panasonic/LUMIX text (strong)."""

    ECOSYSTEM = "Panasonic"
    MODEL_MAP = {
        "DC-S5M2X": "S5IIX",
        "DC-S5M2": "S5II",
        "DC-S5": "S5",
        "DC-S1RM2": "S1RII",
        "DC-S1M2": "S1II",
        "DC-S1H": "S1H",
        "DC-GH7": "GH7",
        "DC-GH6": "GH6",
        "DC-GH5M2": "GH5II",
        "DC-GH5S": "GH5S",
        "DC-GH5": "GH5",
        "DC-BS1H": "BS1H",
        "DC-BGH1": "BGH1",
        "AU-EVA1": "EVA1",
        "AU-V35LT1": "VariCam LT",
        "AU-V35C1": "VariCam 35",
        "VariCam LT": "VariCam LT",
        "VariCam 35": "VariCam 35",
    }
    _BRAND_RE = re.compile(r'Panasonic|LUMIX', re.IGNORECASE)
    _RAW_MODEL_RE = re.compile(r'\b((?:DC|AU|AG|AJ)-[A-Z]{1,4}\d[A-Z0-9]*)\b')
    _PANA_DCIM_RE = re.compile(r'/DCIM/\d{3}_?PANA[^/]*/', re.IGNORECASE)

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        ext = file_path.suffix.lower()
        posix = file_path.as_posix()
        upper = posix.upper()
        evidence: List[DetectionEvidence] = []

        if ext == ".mxf" and "/CONTENTS/VIDEO/" in upper:
            evidence.append(self._strong("/CONTENTS/VIDEO/ (P2)", method="path_structure"))
            model = self._model_from_p2_xml(file_path, context)
            if model:
                evidence.append(self._strong(f"P2 clip XML model={model}", model, method="sidecar"))
            return evidence

        if "/PRIVATE/AVCHD/" in upper:
            evidence.append(self._strong("/PRIVATE/AVCHD/ (shared by several brands)",
                                         confidence="inferred", method="path_structure"))

        if ext not in self.HEADER_EXTENSIONS:
            return evidence
        if self._standing_down(file_path, context):
            return []
        if self._PANA_DCIM_RE.search(posix):
            evidence.append(self._strong("DCIM ..._PANA folder", method="path_structure"))
        info = _read_quicktime_brand_info(str(file_path), context)
        if info:
            text = info["text"]
            m = self._BRAND_RE.search(text)
            if m or "PANA" in info["udta"]:
                evidence.append(self._strong(
                    f"QuickTime header marker '{m.group(0) if m else 'PANA atom'}'"))
                model = _match_model_map(text, self.MODEL_MAP) or self._raw_model(text)
                if model:
                    evidence.append(self._strong(f"QuickTime header model={model}", model))
        return evidence

    def _raw_model(self, text: str) -> Optional[str]:
        m = self._RAW_MODEL_RE.search(text)
        return _clean_model_token(m.group(1)) if m else None

    def _model_from_p2_xml(self, file_path: Path, context: dict) -> Optional[str]:
        contents = None
        for parent in file_path.parents:
            if parent.name.upper() == "CONTENTS":
                contents = parent
                break
        if contents is None:
            return None
        cache = context.setdefault("p2_xml_cache", {})
        key = str(file_path)
        if key in cache:
            return cache[key]
        model = None
        # P2 video essence is <clip>V.MXF / <clip>.MXF; the clip XML is <clip>.XML.
        stem = file_path.stem
        candidates = {stem, stem[:-1] if len(stem) > 6 and stem[-1].upper() == "V" else stem}
        try:
            clip_dir = next((d for d in contents.iterdir()
                             if d.is_dir() and d.name.upper() == "CLIP"), None)
            if clip_dir is not None:
                for f in clip_dir.iterdir():
                    if f.suffix.lower() == ".xml" and f.stem.upper() in {c.upper() for c in candidates}:
                        with open(f, "r", encoding="utf-8", errors="ignore") as fh:
                            text = fh.read(65536)
                        mm = re.search(r'<Model>\s*([^<]+?)\s*</Model>', text)
                        if mm:
                            raw = mm.group(1)
                            model = (_match_model_map(raw, self.MODEL_MAP)
                                     or _clean_model_token(raw))
                        break
        except OSError:
            model = None
        cache[key] = model
        return model


# ============================================================================
# GOPRO DETECTOR
# ============================================================================

class GoProDetector(_HeaderBrandDetector):
    """GoPro HERO cameras (.MP4).

    Strong: GoPro text in the header (handler names "GoPro AVC"/"GoPro MET",
    udta) or a GoPro ``FIRM`` firmware atom. Inferred: only the GX/GH/GP/GOPR
    filename pattern. The ``.LRV`` low-res files are in-camera proxies (see
    in_camera_proxy_reason) and are never claimed."""

    ECOSYSTEM = "GoPro"
    MODEL_MAP: Dict[str, str] = {}
    # Firmware prefix (udta FIRM, e.g. "H22.01.02.01.00") → body.
    FIRMWARE_MAP = {
        "H24": "HERO13",
        "H23": "HERO12",
        "H22": "HERO11",
        "H21": "HERO10",
        "HD9": "HERO9",
        "HD8": "HERO8",
        "HD7": "HERO7",
        "HD6": "HERO6",
    }
    _BRAND_RE = re.compile(r'GoPro', re.IGNORECASE)
    _HERO_RE = re.compile(r'\bHERO\s?(\d{1,2})\b', re.IGNORECASE)
    _FIRM_RE = re.compile(r'^(H\d{2}|HD\d)\.\d')
    FILENAME_RE = re.compile(r'^(?:G[XHPS]\d{6}|GOPR\d{4})$', re.IGNORECASE)

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        if file_path.suffix.lower() not in self.HEADER_EXTENSIONS:
            return []
        if self._standing_down(file_path, context):
            return []
        evidence: List[DetectionEvidence] = []
        info = _read_quicktime_brand_info(str(file_path), context)
        if info:
            text = info["text"]
            firm = info["udta"].get("FIRM", b"").decode("latin-1", "ignore").strip("\x00 ")
            firm_match = self._FIRM_RE.match(firm)
            m = self._BRAND_RE.search(text)
            if m or firm_match:
                evidence.append(self._strong(
                    f"QuickTime header marker '{m.group(0) if m else 'FIRM ' + firm}'"))
                model = None
                hm = self._HERO_RE.search(text)
                if hm:
                    model = f"HERO{int(hm.group(1))}"
                elif firm_match:
                    model = self.FIRMWARE_MAP.get(firm_match.group(1).upper())
                if model:
                    evidence.append(self._strong(f"QuickTime header model={model}", model))
        if self.FILENAME_RE.match(file_path.stem):
            evidence.append(self._strong(
                f"GoPro filename pattern ({file_path.name})",
                confidence="inferred", method="naming_pattern"))
        return evidence

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if cam_type != self.ECOSYSTEM and not cam_type.upper().startswith("HERO"):
            return False
        m = self._HERO_RE.search(camera_str or "")
        if not m:
            return False
        label = f"HERO{int(m.group(1))}"
        result.add_evidence(DetectionEvidence(
            method="resolve_metadata", source=f"Camera Type={camera_str}",
            confidence="strong", camera_type=self.ECOSYSTEM, camera_label=label))
        if result.camera_label in (self.ECOSYSTEM, "", None):
            result.camera_label = label
            if result.confidence != "definitive":
                result.confidence = "strong"
        return True


# ============================================================================
# NIKON DETECTOR
# ============================================================================

class NikonDetector(_HeaderBrandDetector):
    """Nikon Z bodies. ``.NEV`` (N-RAW) is definitive; ``.MOV``/``.MP4`` need a
    NIKON marker in the header (``NCDT`` udta atom / make text)."""

    ECOSYSTEM = "Nikon"
    HEADER_EXTENSIONS = (".mov", ".mp4", ".nev")
    # Keys carry the NIKON prefix so a short model token ("ZR", "Z f") can only
    # match where Nikon actually wrote its make + model.
    MODEL_MAP = {
        "NIKON Z 6_3": "Z6III",
        "NIKON Z6_3": "Z6III",
        "NIKON Z 6III": "Z6III",
        "NIKON Z 5_2": "Z5II",
        "NIKON Z50_2": "Z50II",
        "NIKON Z 7_2": "Z7II",
        "NIKON Z 6_2": "Z6II",
        "NIKON Z 9": "Z9",
        "NIKON Z 8": "Z8",
        "NIKON Z fc": "Zfc",
        "NIKON Z f": "Zf",
        "NIKON Z 30": "Z30",
        "NIKON ZR": "ZR",
    }
    _BRAND_RE = re.compile(r'NIKON')

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        ext = file_path.suffix.lower()
        if ext not in self.HEADER_EXTENSIONS:
            return []
        evidence: List[DetectionEvidence] = []
        if ext == ".nev":
            evidence.append(self._strong(".nev (N-RAW)", confidence="definitive",
                                         method="extension"))
        elif self._standing_down(file_path, context):
            return []
        text = _brand_text(file_path, context)
        if self._BRAND_RE.search(text.upper()):
            if ext != ".nev":
                evidence.append(self._strong("QuickTime header marker 'NIKON'"))
            model = _match_model_map(text, self.MODEL_MAP)
            if model:
                evidence.append(self._strong(
                    f"QuickTime header model={model}", model,
                    confidence="definitive" if ext == ".nev" else "strong"))
        return evidence


# ============================================================================
# ATOMOS DETECTOR
# ============================================================================

class AtomosDetector(_HeaderBrandDetector):
    """Atomos external ProRes/DNx recorders (Ninja / Shogun / Sumo).

    Strong on an ATOMOS maker marker in udta/meta (Ninja/Shogun/Sumo then
    name the model; without the marker they are just words). Stands down on
    Apple-device and Blackmagic-marked files (those belong to their own
    detectors)."""

    ECOSYSTEM = "Atomos"
    MODEL_MAP = {
        "Ninja V+": "Ninja V+",
        "Ninja Ultra": "Ninja Ultra",
        "Ninja Phone": "Ninja Phone",
        "Ninja V": "Ninja V",
        "Ninja": "Ninja",
        "Shogun Connect": "Shogun Connect",
        "Shogun Ultra": "Shogun Ultra",
        "Shogun Inferno": "Shogun Inferno",
        "Shogun Studio": "Shogun Studio",
        "Shogun 7": "Shogun 7",
        "Shogun": "Shogun",
        "Sumo 19": "Sumo 19",
        "Sumo": "Sumo",
    }
    # The maker marker is REQUIRED: "Ninja" / "Shogun" / "Sumo" alone are
    # ordinary words (a clip called "Ninja_Edit.mov") and only name the model
    # once the file is known to be an Atomos recording.
    _BRAND_RE = re.compile(r'\bATOMOS\b', re.IGNORECASE)

    def _standing_down(self, file_path: Path, context: dict) -> bool:
        if _is_apple_device_file(str(file_path), context):
            return True
        if file_path.suffix.lower() == ".mov":
            is_bmd, _ = _blackmagic_detector._read_blackmagic_metadata(str(file_path), context)
            return is_bmd
        return False

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        if file_path.suffix.lower() not in self.HEADER_EXTENSIONS:
            return []
        text = _brand_text(file_path, context)
        m = self._BRAND_RE.search(text)
        if not m or self._standing_down(file_path, context):
            return []
        evidence = [self._strong(f"QuickTime header marker '{m.group(0)}'")]
        model = _match_model_map(text, self.MODEL_MAP)
        if model:
            evidence.append(self._strong(f"QuickTime header model={model}", model))
        return evidence


# ============================================================================
# FUJIFILM DETECTOR
# ============================================================================

class FujifilmDetector(_HeaderBrandDetector):
    """Fujifilm X / GFX bodies (.MOV/.MP4).

    Strong on a FUJIFILM maker marker in the QuickTime udta/meta text; the
    model only when a model string is present (else the bare ``Fujifilm``
    label → review). Stands down on Apple-device, Blackmagic-marked and
    Nikon-marked files."""

    ECOSYSTEM = "Fujifilm"
    MODEL_MAP = {
        "GFX100S II": "GFX100SII",
        "GFX100 II": "GFX100II",
        "GFX100RF": "GFX100RF",
        "GFX100S": "GFX100S",
        "GFX100": "GFX100",
        "X-H2S": "XH2S",
        "X-H2": "XH2",
        "X-T5": "XT5",
        "X-T4": "XT4",
        "X-S20": "XS20",
        "X-M5": "XM5",
        "X100VI": "X100VI",
    }
    _BRAND_RE = re.compile(r'FUJIFILM', re.IGNORECASE)

    def _standing_down(self, file_path: Path, context: dict) -> bool:
        if _is_apple_device_file(str(file_path), context):
            return True
        if NikonDetector._BRAND_RE.search(_brand_text(file_path, context).upper()):
            return True
        if file_path.suffix.lower() == ".mov":
            is_bmd, _ = _blackmagic_detector._read_blackmagic_metadata(str(file_path), context)
            return is_bmd
        return False

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        if file_path.suffix.lower() not in self.HEADER_EXTENSIONS:
            return []
        text = _brand_text(file_path, context)
        m = self._BRAND_RE.search(text)
        if not m or self._standing_down(file_path, context):
            return []
        evidence = [self._strong(f"QuickTime header marker '{m.group(0)}'")]
        model = _match_model_map(text, self.MODEL_MAP)
        if model:
            evidence.append(self._strong(f"QuickTime header model={model}", model))
        return evidence


# ============================================================================
# INSTA360 DETECTOR
# ============================================================================

class Insta360Detector(_HeaderBrandDetector):
    """Insta360 360° / action cameras.

    ``.insv`` (Insta360's dual-fisheye MP4) is definitive for the ecosystem;
    a ``.mp4``/``.mov`` needs an Insta360 marker in the header. The model is
    named only when the header carries it. ``.lrv`` low-res files are in-camera
    proxies (never claimed). Stands down on Apple-device and Blackmagic-marked
    files."""

    ECOSYSTEM = "Insta360"
    HEADER_EXTENSIONS = (".mov", ".mp4", ".insv")
    MODEL_MAP = {
        "Insta360 Ace Pro 2": "Insta360 Ace Pro 2",
        "Insta360 Ace Pro": "Insta360 Ace Pro",
        "Insta360 ONE RS": "Insta360 ONE RS",
        "Insta360 GO 3S": "Insta360 GO 3S",
        "Insta360 GO 3": "Insta360 GO 3",
        "Insta360 Pro 2": "Insta360 Pro 2",
        "Insta360 Titan": "Insta360 Titan",
        "Insta360 X4": "Insta360 X4",
        "Insta360 X3": "Insta360 X3",
    }
    _BRAND_RE = re.compile(r'Insta360', re.IGNORECASE)

    def _standing_down(self, file_path: Path, context: dict) -> bool:
        if _is_apple_device_file(str(file_path), context):
            return True
        if file_path.suffix.lower() == ".mov":
            is_bmd, _ = _blackmagic_detector._read_blackmagic_metadata(str(file_path), context)
            return is_bmd
        return False

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        ext = file_path.suffix.lower()
        if ext not in self.HEADER_EXTENSIONS:
            return []
        evidence: List[DetectionEvidence] = []
        if ext == ".insv":
            evidence.append(self._strong(".insv (Insta360)", confidence="definitive",
                                         method="extension"))
        elif self._standing_down(file_path, context):
            return []
        text = _brand_text(file_path, context)
        m = self._BRAND_RE.search(text)
        if m:
            if ext != ".insv":
                evidence.append(self._strong(f"QuickTime header marker '{m.group(0)}'"))
            model = _match_model_map(text, self.MODEL_MAP)
            if model:
                evidence.append(self._strong(
                    f"QuickTime header model={model}", model,
                    confidence="definitive" if ext == ".insv" else "strong"))
        return evidence


# ============================================================================
# AUDIO RECORDER DETECTOR
# ============================================================================

class AudioRecorderDetector(BaseDetector):
    """
    Detects audio recorder folders (Sound Devices, Tentacle, Zoom).
    Note: This detector works on directories, not individual files.
    It's used during reorganization planning, not during the main file scan.
    """

    # Sound Devices recorder patterns
    _SD_RECORDER_PATTERN = re.compile(
        r'\b(833|633|688|664|mixpre[- ]?\d+|scorpio)\b', re.IGNORECASE
    )
    _TRACKE_PATTERN = re.compile(r'\b(track\s*e)\b', re.IGNORECASE)

    MODEL_MAP = {
        "833": "833",
        "633": "633",
        "688": "688",
        "664": "664",
        "scorpio": "Scorpio",
    }

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        # Audio detection is folder-based, not file-based
        # This is intentionally empty for the main file scan
        return []

    def detect_recorder_model(self, folder_path: Path) -> Optional[str]:
        """Detect audio recorder model from folder name and contents."""
        folder_str = str(folder_path)

        # Check folder path for recorder patterns
        match = self._SD_RECORDER_PATTERN.search(folder_str)
        if match:
            raw = match.group(1)
            label = self.MODEL_MAP.get(raw.lower(), raw)
            if 'mixpre' in raw.lower():
                label = raw.replace(' ', '-')
            return label

        match = self._TRACKE_PATTERN.search(folder_str)
        if match:
            return "Track E"

        # Check for SDINFO.JSON (Sound Devices indicator)
        sdinfo = folder_path / "SDINFO.JSON"
        if not sdinfo.exists():
            sdinfo = folder_path / "sdinfo.json"
        if sdinfo.exists():
            return "Sound Devices"

        return None



# ============================================================================
# PHOTO DETECTOR
# ============================================================================

class PhotoDetector(BaseDetector):
    """
    Detects photos in known camera structures.
    Photos are reorganized but never proxied.
    """

    # Raw extension → likely manufacturer
    _RAW_EXT_MAP = {
        '.cr2': 'Canon',
        '.cr3': 'Canon',
        '.arw': 'Sony',
        '.nef': 'Nikon',
        '.raf': 'Fujifilm',
        '.orf': 'Olympus',
    }

    def collect_evidence(self, file_path: Path, context: dict) -> List[DetectionEvidence]:
        ext = file_path.suffix.lower()
        if ext not in PHOTO_EXTENSIONS:
            return []

        evidence = []
        path_str = str(file_path)

        # Check if in a DCIM structure (standard camera photo storage)
        if '/DCIM/' in path_str:
            evidence.append(DetectionEvidence(
                method="path_structure",
                source="/DCIM/",
                confidence="strong",
                camera_type="Photo",
                camera_label=None,
            ))

        # Check raw extension for manufacturer hint
        manufacturer = self._RAW_EXT_MAP.get(ext)
        if manufacturer:
            evidence.append(DetectionEvidence(
                method="extension",
                source=f"{ext} → {manufacturer}",
                confidence="strong",
                camera_type="Photo",
                camera_label=manufacturer,
            ))
        elif ext in ('.jpg', '.jpeg', '.heif', '.heic'):
            # Generic photo — only if in a recognizable structure
            if '/DCIM/' in path_str:
                evidence.append(DetectionEvidence(
                    method="extension",
                    source=ext,
                    confidence="inferred",
                    camera_type="Photo",
                    camera_label=None,
                ))
            # Don't classify random JPEGs as photos without structural evidence
        elif ext == '.dng':
            # DNG could be photo or video frames — if in DCIM, it's photo
            if '/DCIM/' in path_str:
                evidence.append(DetectionEvidence(
                    method="extension",
                    source=".dng in DCIM",
                    confidence="strong",
                    camera_type="Photo",
                    camera_label=None,
                ))

        return evidence



# ============================================================================
# DETECTOR REGISTRY & DISPATCHER
# ============================================================================

# Singleton detector instances
_red_detector = REDDetector()
_blackmagic_detector = BlackmagicDetector()
_canon_detector = CanonDetector()
_sony_detector = SonyDetector()
_arri_detector = ARRIDetector()
_apple_detector = AppleDetector()
_dji_detector = DJIDetector()
_panasonic_detector = PanasonicDetector()
_gopro_detector = GoProDetector()
_nikon_detector = NikonDetector()
_atomos_detector = AtomosDetector()
_fujifilm_detector = FujifilmDetector()
_insta360_detector = Insta360Detector()
_photo_detector = PhotoDetector()
_audio_detector = AudioRecorderDetector()

# Ordered by specificity: definitive-extension detectors first,
# then path-structure detectors, then naming-pattern detectors
DETECTORS: List[BaseDetector] = [
    _red_detector,        # .r3d is definitive
    _blackmagic_detector, # .braw is definitive, MOV header check
    _canon_detector,      # .crm definitive, path structure, _CANON marker
    _sony_detector,       # Path structure (M4ROOT, XDROOT)
    _arri_detector,       # .ari definitive, naming + ALE for .mxf/.mov
    _apple_detector,      # iPhone/iPad QuickTime keys metadata in .mov/.mp4
    _dji_detector,        # DJI header markers / DJI_ filenames (+ .SRT)
    _panasonic_detector,  # P2 CONTENTS/VIDEO, LUMIX PANA header
    _gopro_detector,      # GoPro header / FIRM atom / GX filenames
    _nikon_detector,      # .nev definitive, NIKON header markers
    _atomos_detector,     # Atomos Ninja/Shogun header markers
    _fujifilm_detector,   # FUJIFILM header markers (X / GFX)
    _insta360_detector,   # .insv definitive, Insta360 header markers
    _photo_detector,      # Photo extensions in known structures
]

# Map camera_type to its detector for Resolve evidence
_DETECTOR_MAP: Dict[str, BaseDetector] = {
    "RED": _red_detector,
    "Blackmagic": _blackmagic_detector,
    "Canon_MXF": _canon_detector,
    "Canon_CRM": _canon_detector,
    "Canon_MP4": _canon_detector,
    "Sony": _sony_detector,
    "ARRI": _arri_detector,
    "Apple": _apple_detector,
    "DJI": _dji_detector,
    "Panasonic": _panasonic_detector,
    "GoPro": _gopro_detector,
    "Nikon": _nikon_detector,
    "Atomos": _atomos_detector,
    "Fujifilm": _fujifilm_detector,
    "Insta360": _insta360_detector,
}


# ============================================================================
# IN-CAMERA PROXIES
# ============================================================================
# Bodies that record a low-res proxy alongside the original write it as an
# ordinary .MP4/.MOV carrying the SAME make/model metadata as the original, so
# every detector above happily claims it as camera media. The app transcodes
# camera ORIGINALS only, so these are recognized here and kept out of the clip
# list (scan) — they are not "unclassified" either (reorg).
#
#   Canon C400 / C80 / C50 (verified on real cards): `<clip>_CANON_Proxy.MP4`
#     (+ .XML / .CPF). The original's NewsML sidecar lists it as
#     rendition="rnd:lowRes". DITs offload the proxy SD card into a sibling
#     folder such as `CanonF_0001_InCamProxy`, often flattened.
#   Sony XAVC (FX3/FX6/FX9/FX30, A7S III…): `M4ROOT/SUB/C0001S03.MP4`;
#     XDCAM: `XDROOT/Sub/`. These have no `/M4ROOT/CLIP/` marker but sit under
#     the card's MEDIAPRO.XML, so SonyDetector's fallback would claim them.
#   Blackmagic bodies / DIT offloads: a folder named `Proxy`, `Proxies`, or
#     `…InCamProxy` / `… Proxy` holding the proxies beside the originals.
#
# `*_Proxy` folders are the app's OWN output and are pruned by every walk
# before files are ever looked at, so they never reach this predicate.

_PROXY_STEM_RE = re.compile(r'_proxy$', re.IGNORECASE)
_SONY_PROXY_DIR_MARKERS = ('/m4root/sub/', '/xdroot/sub/')
_SONY_PROXY_STEM_RE = re.compile(r'^(.+?)S\d{2}$', re.IGNORECASE)
# A folder whose name ENDS in a proxy word: "Proxy", "Proxies",
# "CanonF_0001_InCamProxy", "A001 Proxy", "B-cam_in-camera-proxies".
# Requires a word boundary (or the in-cam prefix) so "NoProxy"-style names
# and words merely containing "proxy" don't qualify.
_PROXY_DIR_RE = re.compile(
    r'(?:^|[\W_])(?:in[\W_]?cam(?:era)?[\W_]?)?prox(?:y|ies)$'
    r'|incam(?:era)?prox(?:y|ies)$',
    re.IGNORECASE,
)


# Low-res proxy files some bodies write beside every original, under their own
# extension: GoPro ``GL010123.LRV`` next to ``GX010123.MP4``, DJI
# ``DJI_0001.LRF`` next to ``DJI_0001.MP4``. Never originals, never transcoded.
IN_CAMERA_PROXY_EXTENSIONS = frozenset({'.lrv', '.lrf'})
_IN_CAMERA_PROXY_EXT_REASONS = {
    '.lrv': "GoPro / Insta360 low-res proxy (.LRV)",
    '.lrf': "DJI low-res proxy (.LRF)",
}
_GOPRO_LRV_STEM_RE = re.compile(r'^GL(\d{6})$', re.IGNORECASE)


def in_camera_proxy_reason(file_path) -> Optional[str]:
    """Why ``file_path`` is a camera-written proxy rather than an original, or
    None when it is not one. Pure path inspection — no disk access."""
    p = Path(file_path)
    ext_reason = _IN_CAMERA_PROXY_EXT_REASONS.get(p.suffix.lower())
    if ext_reason:
        return ext_reason
    if _PROXY_STEM_RE.search(p.stem):
        return "camera proxy filename (*_Proxy)"
    posix = p.as_posix().casefold()
    if '/contents/proxy/' in posix:
        return "Panasonic P2 proxy folder (CONTENTS/PROXY)"
    for marker in _SONY_PROXY_DIR_MARKERS:
        if marker in posix:
            return f"Sony proxy folder ({marker.strip('/').upper()})"
    if _PROXY_DIR_RE.search(p.parent.name):
        return f"proxy folder ({p.parent.name})"
    return None


def in_camera_proxy_source_stem(file_path) -> str:
    """Best-effort stem of the ORIGINAL clip an in-camera proxy mirrors:
    `X_CANON_Proxy` → `X_CANON`, Sony `C0001S03` → `C0001`; a proxy in a
    `Proxy/` folder keeps the original's stem as-is."""
    p = Path(file_path)
    if p.suffix.lower() == '.lrv':
        # GoPro names the LRV GL<chapter><number>; the original is GX (HEVC),
        # the most common recording — best effort, as for the other cases.
        m = _GOPRO_LRV_STEM_RE.match(p.stem)
        return f"GX{m.group(1)}" if m else p.stem
    stem = _PROXY_STEM_RE.sub('', p.stem)
    if any(m in p.as_posix().casefold() for m in _SONY_PROXY_DIR_MARKERS):
        m = _SONY_PROXY_STEM_RE.match(stem)
        if m:
            stem = m.group(1)
    return stem


def _best_labeled(evidence_list: List[DetectionEvidence]) -> Optional[str]:
    """Return the camera_label from the HIGHEST-confidence labeled evidence item,
    breaking ties by first-seen (stable) order (finding #50).

    The previous label selection used ``conf_rank >= best_rank`` while iterating
    in evidence-append order, so when two labeled items tied at the top rank the
    LAST one appended won — making the chosen label depend on detector
    registration / append order rather than evidence strength. Picking the
    max-confidence labeled item (stable on ties) is order-independent: a weaker
    label can never be selected over a stronger one.
    """
    best_label: Optional[str] = None
    best_rank = -1
    for ev in evidence_list:
        if not ev.camera_label:
            continue
        rank = _CONFIDENCE_RANK.get(ev.confidence, 0)
        if rank > best_rank:
            best_rank = rank
            best_label = ev.camera_label
    return best_label


def classify_media_file(file_path: str, context: dict = None) -> Optional[CameraDetectionResult]:
    """
    Classify a single media file by running all detectors and fusing evidence.

    Returns CameraDetectionResult or None if no detector recognizes the file.
    """
    fp = Path(file_path)
    if context is None:
        context = {}

    # Collect evidence from all detectors
    all_evidence: List[DetectionEvidence] = []
    for detector in DETECTORS:
        evidence = detector.collect_evidence(fp, context)
        all_evidence.extend(evidence)

    if not all_evidence:
        return None

    # Group evidence by camera_type
    by_type: Dict[str, List[DetectionEvidence]] = {}
    for ev in all_evidence:
        by_type.setdefault(ev.camera_type, []).append(ev)

    # Determine media_kind from which detector(s) contributed evidence
    media_kind = "video"
    if "Photo" in by_type and len(by_type) == 1:
        media_kind = "photo"

    # If only one camera_type has evidence, use it
    if len(by_type) == 1:
        cam_type = next(iter(by_type))
        evidence_list = by_type[cam_type]
        best_confidence = "inferred"
        for ev in evidence_list:
            if _CONFIDENCE_RANK.get(ev.confidence, 0) > _CONFIDENCE_RANK.get(best_confidence, 0):
                best_confidence = ev.confidence
        # Label = the HIGHEST-confidence labeled evidence (deterministic by
        # rank, not by detector/append order — finding #50). Falls back to the
        # ecosystem type when no evidence carries a label.
        best_label = _best_labeled(evidence_list) or cam_type

        return CameraDetectionResult(
            camera_type=cam_type,
            camera_label=best_label,
            confidence=best_confidence,
            evidence=all_evidence,
            media_kind=media_kind,
        )

    # Multiple camera types have evidence — pick the strongest
    best_type = None
    best_conf = -1
    for cam_type, evs in by_type.items():
        max_conf = max(_CONFIDENCE_RANK.get(ev.confidence, 0) for ev in evs)
        if max_conf > best_conf:
            best_conf = max_conf
            best_type = cam_type

    # Check for conflicts — two types with same confidence
    conflict_types = [
        ct for ct, evs in by_type.items()
        if max(_CONFIDENCE_RANK.get(ev.confidence, 0) for ev in evs) == best_conf
    ]

    if len(conflict_types) > 1:
        # Genuine conflict. Labels are picked by highest confidence (finding
        # #50) so a weaker label can't be chosen over a stronger one just by
        # append order; the conflict itself is still surfaced for user review.
        best_label = _best_labeled(by_type.get(best_type, [])) or best_type

        candidates = [
            (ct, _best_labeled(by_type[ct]) or ct)
            for ct in conflict_types
        ]

        return CameraDetectionResult(
            camera_type=best_type,
            camera_label=best_label,
            confidence="conflicting",
            evidence=all_evidence,
            candidates=candidates,
            conflict_reason=f"Evidence for multiple camera types: {', '.join(conflict_types)}",
            media_kind=media_kind,
        )

    # Clear winner
    evidence_list = by_type[best_type]
    best_confidence = "inferred"
    for ev in evidence_list:
        if _CONFIDENCE_RANK.get(ev.confidence, 0) > _CONFIDENCE_RANK.get(best_confidence, 0):
            best_confidence = ev.confidence
    # Label = highest-confidence labeled evidence (deterministic — finding #50).
    best_label = _best_labeled(evidence_list) or best_type

    return CameraDetectionResult(
        camera_type=best_type,
        camera_label=best_label,
        confidence=best_confidence,
        evidence=all_evidence,
        media_kind=media_kind,
    )


def add_resolve_evidence(camera_str: str, detection: CameraDetectionResult) -> bool:
    """
    Add Resolve metadata evidence to an existing detection result.
    Routes to the appropriate detector based on camera_type.
    Returns True if evidence was added.
    """
    cam_type = detection.camera_type
    detector = _DETECTOR_MAP.get(cam_type)
    if detector:
        return detector.add_resolve_evidence(camera_str, cam_type, detection)

    # If cam_type is already a refined label (e.g., "C300Mk3"), find the
    # ecosystem detector and pass the original ecosystem type for correct gating
    for ecosystem_type, det in _DETECTOR_MAP.items():
        if hasattr(det, 'MODEL_MAP') and cam_type in det.MODEL_MAP.values():
            return det.add_resolve_evidence(camera_str, ecosystem_type, detection)

    return False


