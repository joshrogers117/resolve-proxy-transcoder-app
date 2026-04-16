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
        "DSMC3": "DSMC3",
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
            for keyword, label in self.MODEL_MAP.items():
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

        # Reconcile the two signals. Serial wins when it's MORE specific within
        # the same family (e.g. keyword="Komodo", serial="Komodo-X" → use
        # serial). Otherwise prefer keyword (it's verified against more files).
        result = keyword_model
        if serial_model:
            if not keyword_model:
                result = serial_model
            elif serial_model.startswith(keyword_model) and serial_model != keyword_model:
                # serial is a more-specific variant of the keyword family
                result = serial_model
            elif keyword_model.startswith(serial_model) and keyword_model != serial_model:
                # keyword is more specific — keep keyword
                pass
            # else: disagree across families — trust keyword

        cache[cache_key] = result
        return result

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if cam_type != "RED":
            return False
        name_upper = camera_str.upper()
        for keyword, label in self.MODEL_MAP.items():
            if keyword.upper() in name_upper:
                ev = DetectionEvidence(
                    method="resolve_metadata",
                    source=f"Camera Type={camera_str}",
                    confidence="strong",
                    camera_type="RED",
                    camera_label=label,
                )
                result.add_evidence(ev)
                result.camera_label = label
                if result.confidence != "definitive":
                    result.confidence = "strong"
                return True
        # Use raw string if no model matched
        if camera_str.strip():
            ev = DetectionEvidence(
                method="resolve_metadata",
                source=f"Camera Type={camera_str}",
                confidence="inferred",
                camera_type="RED",
                camera_label=camera_str.strip(),
            )
            result.add_evidence(ev)
            if not result.camera_label or result.camera_label == "RED":
                result.camera_label = camera_str.strip()
            return True
        return False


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
        Read first AND last 128 KB of a Blackmagic file.

        Returns (is_blackmagic, model):
          - is_blackmagic: True if the 'blackmagic-design' marker is present
            (always True for .braw since they're definitively Blackmagic;
            this matters mainly for .mov disambiguation)
          - model: friendly label from MODEL_MAP if a model keyword is found
            in the bytes, else None

        Cached by file path in the shared 'bmd_mov_cache' context dict.
        """
        cache = context.setdefault('bmd_mov_cache', {})
        if file_path in cache:
            return cache[file_path]

        # BRAW puts model metadata in the moov atom at the END of the file.
        # For multi-hour clips the moov can be several MB, so read a generous
        # tail. Head is small — only used for the 'blackmagic-design' marker
        # in MOVs where it tends to live early in the moov.
        marker = b'blackmagic-design'
        head_size = 128 * 1024
        tail_size = 4 * 1024 * 1024
        is_blackmagic = False
        model: Optional[str] = None
        scanned = b''

        try:
            file_size = os.path.getsize(file_path)
            with open(file_path, 'rb') as f:
                head = f.read(head_size)
                scanned = head
                if file_size > head_size:
                    f.seek(-min(tail_size, file_size - head_size), 2)
                    tail = f.read(tail_size)
                    scanned = head + b'\x00' + tail
        except (OSError, IOError):
            cache[file_path] = (False, None)
            return (False, None)

        if marker in scanned:
            is_blackmagic = True

        # .braw is definitively Blackmagic from the extension alone, so still
        # scan for the model even when the 'blackmagic-design' marker isn't
        # present (BRAW metadata uses 'mdtacamera_type' atoms, not the marker)
        if Path(file_path).suffix.lower() == '.braw':
            is_blackmagic = True

        if is_blackmagic:
            for keyword, label in self.MODEL_MAP.items():
                if keyword.encode('ascii', errors='ignore') in scanned:
                    model = label
                    break

        cache[file_path] = (is_blackmagic, model)
        return (is_blackmagic, model)

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if cam_type != "Blackmagic":
            return False
        name_upper = camera_str.upper()
        for keyword, label in self.MODEL_MAP.items():
            if keyword.upper() in name_upper:
                ev = DetectionEvidence(
                    method="resolve_metadata",
                    source=f"Camera Type={camera_str}",
                    confidence="strong",
                    camera_type="Blackmagic",
                    camera_label=label,
                )
                result.add_evidence(ev)
                result.camera_label = label
                if result.confidence != "definitive":
                    result.confidence = "strong"
                return True
        if camera_str.strip():
            ev = DetectionEvidence(
                method="resolve_metadata",
                source=f"Camera Type={camera_str}",
                confidence="inferred",
                camera_type="Blackmagic",
                camera_label=camera_str.strip(),
            )
            result.add_evidence(ev)
            if not result.camera_label or result.camera_label == "Blackmagic":
                result.camera_label = camera_str.strip()
            return True
        return False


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
        "EOS C70": "C70",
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
                # Try XML sidecar for model (Canon writes one per clip)
                model = self._detect_model_from_xml(str(file_path), context)
                if model:
                    evidence.append(DetectionEvidence(
                        method="sidecar",
                        source=f"XML sidecar: {model}",
                        confidence="definitive",
                        camera_type="Canon_MXF",
                        camera_label=model,
                    ))
                return evidence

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

        return evidence

    def _detect_model_from_crm(self, crm_path: str) -> Optional[str]:
        """Read Canon model from CRM file header (first 512 bytes)."""
        try:
            with open(crm_path, 'rb') as f:
                data = f.read(512)
            strings = re.findall(b'Canon EOS [\\x20-\\x7e]+', data)
            if strings:
                model_name = strings[0].decode().replace('Canon ', '')
                return self.MODEL_MAP.get(model_name, model_name)
        except Exception:
            pass
        return None

    def _detect_model_from_xml(self, mxf_path: str, context: dict) -> Optional[str]:
        """Read Canon model from XML sidecar alongside MXF file."""
        xml_path = Path(mxf_path).with_suffix('.XML')
        if not xml_path.exists():
            xml_path = Path(mxf_path).with_suffix('.xml')
        if not xml_path.exists():
            return self._detect_model_from_mif(mxf_path, context)

        try:
            import xml.etree.ElementTree as ET
            tree = ET.parse(str(xml_path))
            root = tree.getroot()
            ns = {'canon': 'http://www.canon.com/ns/VideoClip'}
            model_el = root.find('.//canon:ModelName', ns)
            if model_el is None:
                model_el = root.find('.//ModelName')
            if model_el is not None and model_el.text:
                model_name = model_el.text.strip()
                return self.MODEL_MAP.get(model_name, model_name)
        except Exception:
            pass

        return self._detect_model_from_mif(mxf_path, context)

    def _detect_model_from_mxf_header(self, mxf_path: str, context: dict) -> Optional[str]:
        """Read Canon model from MXF file header metadata.

        Canon cinema cameras embed the product/model name in the MXF header
        partition as ASCII or UTF-16BE strings (e.g. "Canon EOS C400",
        "Canon EOS C300 Mark III"). Cached per-folder since every clip on a
        card is shot on the same body.
        """
        folder_key = str(Path(mxf_path).parent)
        mxf_cache = context.setdefault('mxf_header_cache', {})
        if folder_key in mxf_cache:
            return mxf_cache[folder_key]

        try:
            with open(mxf_path, 'rb') as f:
                data = f.read(524288)  # 512KB — MXF header partition
        except Exception as e:
            log.debug(f"MXF header read failed for {mxf_path}: {e}")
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
        models_sorted = sorted(self.MODEL_MAP.items(), key=lambda kv: -len(kv[0]))

        for text in candidates:
            for model_name, label in models_sorted:
                if model_name in text:
                    mxf_cache[folder_key] = label
                    log.info(f"MXF header detection: '{model_name}' → '{label}' from {mxf_path}")
                    return label

            # Unknown-but-recognizable Canon EOS model: capture the raw name.
            m = re.search(r'Canon EOS ([A-Z0-9][A-Za-z0-9 ]{1,30})', text)
            if m:
                raw = m.group(1).strip()
                raw = re.split(r'[^A-Za-z0-9 ]', raw)[0].strip()
                if raw:
                    label = self.MODEL_MAP.get(f"EOS {raw}", raw)
                    mxf_cache[folder_key] = label
                    log.info(f"MXF header detection (unmapped): 'EOS {raw}' → '{label}' from {mxf_path}")
                    return label

        mxf_cache[folder_key] = None
        return None

    def _detect_model_from_mif(self, mxf_path: str, context: dict) -> Optional[str]:
        """Read Canon model from INDEX.MIF binary in CLIPS folder."""
        clips_dir = Path(mxf_path).parent
        cache_key = str(clips_dir)
        mif_cache = context.get('mif_cache', {})
        if cache_key in mif_cache:
            return mif_cache[cache_key]

        mif_path = clips_dir / "INDEX.MIF"
        if not mif_path.exists():
            mif_cache[cache_key] = None
            context['mif_cache'] = mif_cache
            return self._detect_model_from_mxf_header(mxf_path, context)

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

            if model_str and model_str in self.MODEL_MAP:
                result = self.MODEL_MAP[model_str]
                mif_cache[cache_key] = result
                context['mif_cache'] = mif_cache
                log.info(f"MIF detection: '{model_str}' → '{result}' from {mif_path}")
                return result
        except Exception as e:
            log.debug(f"MIF detection failed for {mif_path}: {e}")

        mif_cache[cache_key] = None
        context['mif_cache'] = mif_cache
        return self._detect_model_from_mxf_header(mxf_path, context)

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if not cam_type.startswith("Canon") and cam_type not in self.MODEL_MAP.values():
            return False
        name_upper = camera_str.upper()
        for keyword, label in self.MODEL_MAP.items():
            if keyword.upper() in name_upper:
                ev = DetectionEvidence(
                    method="resolve_metadata",
                    source=f"Camera Type={camera_str}",
                    confidence="strong",
                    camera_type=cam_type,
                    camera_label=label,
                )
                result.add_evidence(ev)
                # Only overwrite if current label is still generic
                if result.camera_label in ("Canon_MXF", "Canon_CRM", "Canon_MP4", "Canon"):
                    result.camera_label = label
                    result.confidence = "strong"
                return True
        # Raw string fallback for unknown Canon models
        if camera_str.strip() and result.camera_label in ("Canon_MXF", "Canon_CRM", "Canon_MP4", "Canon"):
            ev = DetectionEvidence(
                method="resolve_metadata",
                source=f"Camera Type={camera_str}",
                confidence="inferred",
                camera_type=cam_type,
                camera_label=camera_str.strip(),
            )
            result.add_evidence(ev)
            result.camera_label = camera_str.strip()
            return True
        return False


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
        "ILME-FX6": "FX6",
        "ILME-FX9": "FX9",
        "ILME-FX30": "FX30",
        "ILCE-7SM3": "A7SIII",
        "ILCE-7SM4": "A7SIV",
        "ILCE-7M4": "A7IV",
        "ILCE-7RM5": "A7RV",
        "ILCE-1": "A1",
        "ILCE-9M3": "A9III",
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
            if ext in ('.mp4', '.mxf'):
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

        Cached per folder since a card contains clips from a single body.
        """
        folder_key = str(Path(file_path).parent)
        cache = context.setdefault('sony_header_cache', {})
        if folder_key in cache:
            return cache[folder_key]

        try:
            with open(file_path, 'rb') as f:
                data = f.read(524288)
        except Exception:
            cache[folder_key] = None
            return None

        models_sorted = sorted(self.MODEL_MAP.items(), key=lambda kv: -len(kv[0]))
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
            # Namespace varies; try with and without
            ns = {'nrt': 'urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.20'}
            device = root.find('.//nrt:Device', ns)
            if device is None:
                device = root.find('.//{urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.10}Device')
            if device is None:
                device = root.find('.//Device')
            if device is not None:
                mfr = device.get('manufacturer', '')
                model = device.get('modelName', '')
                if mfr.lower() == 'sony' and model:
                    return self.MODEL_MAP.get(model, model)
        except Exception:
            pass
        return None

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

        try:
            import xml.etree.ElementTree as ET
            tree = ET.parse(str(mediapro))
            root = tree.getroot()
            ns = {'sony': 'http://xmlns.sony.net/pro/metadata/mediaprofile'}
            sys_el = root.find('.//sony:System', ns)
            if sys_el is None:
                sys_el = root.find('.//System')
            if sys_el is not None:
                kind = sys_el.get('systemKind', '')
                if kind:
                    return self.MODEL_MAP.get(kind, kind)
        except Exception:
            pass
        return None

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if cam_type != "Sony" and cam_type not in self.MODEL_MAP.values():
            return False
        name_upper = camera_str.upper()
        for keyword, label in self.MODEL_MAP.items():
            if keyword.upper() in name_upper:
                ev = DetectionEvidence(
                    method="resolve_metadata",
                    source=f"Camera Type={camera_str}",
                    confidence="strong",
                    camera_type="Sony",
                    camera_label=label,
                )
                result.add_evidence(ev)
                if result.camera_label in ("Sony",):
                    result.camera_label = label
                    result.confidence = "strong"
                return True
        # Raw string fallback for unknown Sony models
        if camera_str.strip() and result.camera_label in ("Sony",):
            ev = DetectionEvidence(
                method="resolve_metadata",
                source=f"Camera Type={camera_str}",
                confidence="inferred",
                camera_type="Sony",
                camera_label=camera_str.strip(),
            )
            result.add_evidence(ev)
            result.camera_label = camera_str.strip()
            return True
        return False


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

        # Check for ALE sidecar (definitive ARRI evidence)
        ale_dir_cache = context.get('ale_dir_cache', {})
        clip_dir = file_path.parent
        has_ale = self._check_for_ale_cached(clip_dir, ale_dir_cache)
        if not has_ale and clip_dir.parent != clip_dir:
            has_ale = self._check_for_ale_cached(clip_dir.parent, ale_dir_cache)
        context['ale_dir_cache'] = ale_dir_cache

        if has_ale:
            evidence.append(DetectionEvidence(
                method="sidecar",
                source="ALE file present",
                confidence="definitive",
                camera_type="ARRI",
            ))
            # Get specific model from ALE
            model = self._detect_model_from_ale(str(file_path), context)
            if not model:
                model = self._detect_model_from_file_header(str(file_path), context)
            if model:
                evidence.append(DetectionEvidence(
                    method="sidecar",
                    source=f"ALE: Camera_model={model}",
                    confidence="definitive",
                    camera_type="ARRI",
                    camera_label=model,
                ))
            return evidence

        # MXF with cinema naming but no ALE — likely ARRI but not certain
        if ext == '.mxf':
            evidence.append(DetectionEvidence(
                method="naming_pattern",
                source="cinema_clip_pattern + .mxf (no ALE)",
                confidence="inferred",
                camera_type="ARRI",
            ))
            # Try MXF header for ALEXA/AMIRA model strings
            model = self._detect_model_from_file_header(str(file_path), context)
            if model:
                evidence.append(DetectionEvidence(
                    method="header_bytes",
                    source=f"MXF header: {model}",
                    confidence="strong",
                    camera_type="ARRI",
                    camera_label=model,
                ))

        return evidence

    def _detect_model_from_file_header(self, file_path: str, context: dict) -> Optional[str]:
        """Scan first 512 KB of an ARRI file for ALEXA/AMIRA model strings.

        Cached per folder — all clips on a card come from the same body.
        """
        folder_key = str(Path(file_path).parent)
        cache = context.setdefault('arri_header_cache', {})
        if folder_key in cache:
            return cache[folder_key]

        try:
            with open(file_path, 'rb') as f:
                data = f.read(524288)
        except Exception:
            cache[folder_key] = None
            return None

        models_sorted = sorted(self.MODEL_MAP.items(), key=lambda kv: -len(kv[0]))
        texts = [
            data.decode('ascii', errors='ignore'),
            data.decode('utf-16-be', errors='ignore'),
            data.decode('utf-16-le', errors='ignore'),
        ]
        for text in texts:
            for keyword, label in models_sorted:
                if keyword in text:
                    cache[folder_key] = label
                    log.info(f"ARRI header detection: '{keyword}' → '{label}' from {file_path}")
                    return label

        cache[folder_key] = None
        return None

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
        """Read ARRI camera model from ALE file in clip directory."""
        clip_dir = Path(clip_path).parent
        ale_file = None
        for search_dir in [clip_dir, clip_dir.parent]:
            try:
                for f in search_dir.iterdir():
                    if f.suffix.lower() == '.ale':
                        ale_file = f
                        break
            except OSError:
                continue
            if ale_file:
                break

        if not ale_file:
            return None

        ale_cache = context.get('ale_cache', {})
        ale_key = str(ale_file)
        if ale_key in ale_cache:
            return ale_cache[ale_key]

        try:
            with open(ale_file, 'r', encoding='utf-8', errors='ignore') as f:
                lines = f.readlines()

            in_column = False
            in_data = False
            col_idx = -1
            for line in lines:
                line = line.strip()
                if line == 'Column':
                    in_column = True
                    continue
                if in_column:
                    cols = line.split('\t')
                    try:
                        col_idx = cols.index('Camera_model')
                    except ValueError:
                        ale_cache[ale_key] = None
                        context['ale_cache'] = ale_cache
                        return None
                    in_column = False
                    continue
                if line == 'Data':
                    in_data = True
                    continue
                if in_data and col_idx >= 0:
                    fields = line.split('\t')
                    if len(fields) > col_idx:
                        model = fields[col_idx].strip()
                        if model:
                            result = self.MODEL_MAP.get(model, model)
                            ale_cache[ale_key] = result
                            context['ale_cache'] = ale_cache
                            return result

            ale_cache[ale_key] = None
        except Exception:
            ale_cache[ale_key] = None
        context['ale_cache'] = ale_cache
        return None

    def add_resolve_evidence(self, camera_str: str, cam_type: str, result: CameraDetectionResult) -> bool:
        if cam_type != "ARRI" and cam_type not in self.MODEL_MAP.values():
            return False
        name_upper = camera_str.upper()
        for keyword, label in self.MODEL_MAP.items():
            if keyword.upper() in name_upper:
                ev = DetectionEvidence(
                    method="resolve_metadata",
                    source=f"Camera Type={camera_str}",
                    confidence="strong",
                    camera_type="ARRI",
                    camera_label=label,
                )
                result.add_evidence(ev)
                if result.camera_label in ("ARRI",):
                    result.camera_label = label
                    result.confidence = "strong"
                return True
        # Raw string fallback for unknown ARRI models
        if camera_str.strip() and result.camera_label in ("ARRI",):
            ev = DetectionEvidence(
                method="resolve_metadata",
                source=f"Camera Type={camera_str}",
                confidence="inferred",
                camera_type="ARRI",
                camera_label=camera_str.strip(),
            )
            result.add_evidence(ev)
            result.camera_label = camera_str.strip()
            return True
        return False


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
}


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
        best_label = cam_type
        best_confidence = "inferred"

        for ev in evidence_list:
            conf_rank = _CONFIDENCE_RANK.get(ev.confidence, 0)
            best_rank = _CONFIDENCE_RANK.get(best_confidence, 0)
            if conf_rank > best_rank:
                best_confidence = ev.confidence
            if ev.camera_label and conf_rank >= best_rank:
                best_label = ev.camera_label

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
        # Genuine conflict
        best_label = best_type
        for ev in by_type.get(best_type, []):
            if ev.camera_label:
                best_label = ev.camera_label
                break

        candidates = []
        for ct in conflict_types:
            label = ct
            for ev in by_type[ct]:
                if ev.camera_label:
                    label = ev.camera_label
                    break
            candidates.append((ct, label))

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
    best_label = best_type
    best_confidence = "inferred"
    for ev in evidence_list:
        conf_rank = _CONFIDENCE_RANK.get(ev.confidence, 0)
        best_rank = _CONFIDENCE_RANK.get(best_confidence, 0)
        if conf_rank > best_rank:
            best_confidence = ev.confidence
        if ev.camera_label and conf_rank >= best_rank:
            best_label = ev.camera_label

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


