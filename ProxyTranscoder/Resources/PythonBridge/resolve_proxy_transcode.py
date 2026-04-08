#!/usr/bin/env python3
"""
Resolve Proxy Transcode
========================
Automates DaVinci Resolve proxy transcoding for Premiere Pro workflows.

Scans camera cards, auto-detects camera type from clip filenames and folder
structure, creates properly-configured timelines, and renders H.264 proxies
with matching filenames, resolution, frame rate, and audio channel counts.

Designed to be foolproof for freelance DITs on set.

Usage:
  python3 resolve-proxy-transcode.py /path/to/card_folder
  python3 resolve-proxy-transcode.py /path/to/card_folder --output /path/to/proxies
  python3 resolve-proxy-transcode.py /path/to/card_folder --render
  python3 resolve-proxy-transcode.py /path/to/card_folder --dry-run

Environment Setup (macOS — add to ~/.zshrc):
  export RESOLVE_SCRIPT_API="/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
  export RESOLVE_SCRIPT_LIB="/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"
  export PYTHONPATH="$RESOLVE_SCRIPT_API/Modules:$PYTHONPATH"

Author: Clawd (OpenClaw) for Josh Rogers / Emotion Studios
"""

import os
import sys
import re
import json
import itertools
import shutil
import argparse
import logging
from pathlib import Path
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional, List, Tuple, Dict
from datetime import datetime

__version__ = "1.0.0"

# ============================================================================
# LOGGING
# ============================================================================

log = logging.getLogger("proxy-transcode")


# ============================================================================
# CAMERA DETECTION
# ============================================================================

# Known camera card folder structures
# Key: camera type label → detection rules
CAMERA_STRUCTURES = {
    # --- Canon Cinema EOS ---
    # C300 Mk III / C500 Mk II in XF-AVC mode: CanonXXXX/CONTENTS/CLIPS001/*.MXF
    # C500 Mk II in Cinema RAW Light mode: CanonXXXX/CONTENTS/CRM/REEL_XXX/*.CRM
    # R5C: similar Canon structure
    "Canon_MXF": {
        "media_paths": [
            # Glob patterns relative to card root
            "CONTENTS/CLIPS*/*.MXF",
            "CONTENTS/CLIPS*/*.mxf",
        ],
        "folder_markers": ["CONTENTS/CLIPS001"],
        "extensions": {".mxf"},
        "camera_label": None,  # detected from clip metadata
    },
    "Canon_CRM": {
        "media_paths": [
            "CONTENTS/CRM/REEL_*/*.CRM",
            "CONTENTS/CRM/REEL_*/*.crm",
            "CRM/REEL_*/*.CRM",
            "CRM/REEL_*/*.crm",
        ],
        "folder_markers": ["CONTENTS/CRM", "CRM/REEL_001"],
        "extensions": {".crm"},
        "camera_label": None,
    },
    "Canon_MP4": {
        "media_paths": [
            "DCIM/*/*.MP4",
            "DCIM/*/*.mp4",
        ],
        "folder_markers": ["DCIM"],
        "extensions": {".mp4"},
        "camera_label": None,
    },
    # --- ARRI ---
    # Alexa Mini / Mini LF / 35: A001/A001XXXX/*.mxf (ProRes in MXF)
    # The subfolder has the card name + random ARRI suffix
    "ARRI": {
        "media_paths": [
            "*/*.mxf",     # A001XXXX/*.mxf (ProRes in MXF container)
            "*/*.mov",     # A001XXXX/*.mov (ProRes in MOV container)
            "*/*/*.mxf",   # C001R3HC/C001R3HC/*.mxf (double-nested ARRI structure)
            "*/*/*.mov",   # C001R3HC/C001R3HC/*.mov (double-nested ARRI structure)
            "*/*.ari",     # ARRIRAW
            "*/*/*.ari",   # double-nested ARRIRAW
            "*.mxf",
            "*.mov",
            "*.ari",
        ],
        "folder_markers": [],  # ARRI doesn't have distinctive folders
        "extensions": {".mxf", ".ari", ".mov"},
        "camera_label": None,
    },
    # --- Sony ---
    # FX3 / FX6 / Venice / A7S: M4ROOT/CLIP/*.MP4
    "Sony": {
        "media_paths": [
            "M4ROOT/CLIP/*.MP4",
            "M4ROOT/CLIP/*.mp4",
            "PRIVATE/M4ROOT/CLIP/*.MP4",    # Sony alternate structure (D002 style)
            "PRIVATE/M4ROOT/CLIP/*.mp4",
            "XDROOT/Clip/*.MXF",
            "XDROOT/Clip/*.mxf",
        ],
        "folder_markers": ["M4ROOT", "XDROOT", "SONY", "PRIVATE/M4ROOT"],
        "extensions": {".mp4", ".mxf"},
        "camera_label": None,
    },
    # --- RED ---
    # R3D files in numbered subfolders
    "RED": {
        "media_paths": [
            "*/*.R3D",
            "*/*.r3d",
            "*.R3D",
        ],
        "folder_markers": [],
        "extensions": {".r3d"},
        "camera_label": "RED",
    },
    # --- Blackmagic ---
    "Blackmagic": {
        "media_paths": [
            "*.braw",
            "*.BRAW",
        ],
        "folder_markers": [],
        "extensions": {".braw"},
        "camera_label": None,
    },
}

# Video extensions we process
VIDEO_EXTENSIONS = {
    ".mxf", ".mp4", ".mov", ".r3d", ".braw", ".ari",
    ".crm", ".rmf", ".dng",
}

# Extensions to skip (audio-only, sidecar, system files)
SKIP_EXTENSIONS = {
    ".wav", ".bwf", ".xml", ".xmp", ".srt", ".ale",
    ".bin", ".cif", ".mif", ".thm", ".jpg", ".jpeg",
    ".png", ".tiff", ".ds_store",
}

# Clip filename → card ID pattern
# Matches: A001C001..., B005C009..., C005C001..., A_0003C059...
CLIP_CARD_PATTERN = re.compile(r'^([A-Z]_?\d{3,4})C\d{3,4}', re.IGNORECASE)

# RED clip filename → card ID pattern
# RED uses underscore separator: A001_C001_0101AB.R3D
RED_CLIP_PATTERN = re.compile(r'^([A-Z]\d{3,4})_C\d{3,4}', re.IGNORECASE)

# Canon card folder prefix pattern: "Canon" + card ID (with optional underscore)
CANON_CARD_PATTERN = re.compile(r'^Canon([A-Z]_?\d{3,4})$', re.IGNORECASE)

# Minimum clip duration in seconds to not be considered a phantom clip
MIN_CLIP_DURATION_SEC = 1.0


# ============================================================================
# DATA CLASSES
# ============================================================================

@dataclass
class MediaClip:
    """A single media file discovered on a card."""
    path: str
    filename: str
    extension: str
    card_id: str           # e.g., "A001", "B005" (extracted from filename)
    camera_type: str       # e.g., "ARRI", "Sony", "Canon_MXF"
    card_folder: str       # the folder this was found in
    # Populated after Resolve import:
    width: Optional[int] = None
    height: Optional[int] = None
    fps: Optional[float] = None
    audio_channels: Optional[int] = None
    codec: Optional[str] = None
    duration_sec: Optional[float] = None
    is_phantom: bool = False


@dataclass
class CardInfo:
    """A detected camera card with all its clips."""
    card_id: str           # e.g., "A001"
    camera_type: str       # e.g., "ARRI", "Canon_MXF"
    camera_label: str      # user-friendly: "AlexaMini", "C300Mk3"
    card_folder: str       # path to the card folder
    clips: List[MediaClip] = field(default_factory=list)
    already_proxied: bool = False   # True if all clips have existing proxies
    proxied_count: int = 0          # Number of clips with existing proxies

    @property
    def clip_count(self) -> int:
        return len([c for c in self.clips ])


@dataclass
class TimelineSpec:
    """A group of clips with identical specs for one timeline."""
    card_id: str
    camera_label: str
    width: int
    height: int
    fps: float
    audio_channels: int
    clips: List[MediaClip] = field(default_factory=list)
    is_mixed: bool = False  # True if card had multiple specs
    camera_folder: str = ""  # Path to the camera type folder for output routing

    @property
    def timeline_name(self) -> str:
        # Include camera label to avoid collisions (e.g., Alexa Mini C001 vs C500Mk2 C001)
        label = self.camera_label.replace(' ', '_') if self.camera_label else "Unknown"
        if self.is_mixed:
            return f"{label}_{self.card_id}_{self.width}x{self.height}_{self.fps}fps_{self.audio_channels}ch"
        return f"{label}_{self.card_id}"

    @property
    def suggested_bitrate(self) -> int:
        """Auto-suggest bitrate based on resolution and frame rate."""
        pixels = self.width * self.height
        # UHD or below at ≤30fps → 8000
        if pixels <= 3840 * 2160 and self.fps <= 30:
            return 8000
        # UHD at 48-60fps → 16000
        elif pixels <= 3840 * 2160 and self.fps <= 60:
            return 16000
        # >UHD at ≤30fps → 12000
        elif pixels > 3840 * 2160 and self.fps <= 30:
            return 12000
        # >UHD at >30fps → 20000
        else:
            return 20000


@dataclass
class RenderResult:
    """Result of a single render job."""
    timeline_name: str
    card_id: str
    camera_label: str
    output_dir: str
    source_clip_count: int
    output_clip_count: int = 0
    success: bool = False
    error: Optional[str] = None
    duration_sec: float = 0
    xml_files_cleaned: int = 0


# ============================================================================
# CAMERA MODEL DETECTION
# ============================================================================

# Canon model name → friendly label mapping
CANON_MODEL_MAP = {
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


# Sony systemKind → friendly label mapping
SONY_MODEL_MAP = {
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


def detect_sony_model_from_mediapro(mp4_path: str) -> Optional[str]:
    """
    Read Sony camera model from MEDIAPRO.XML in the card's M4ROOT directory.
    Sony stores systemKind (e.g. "ILME-FX3") in the Properties element.
    """
    clip_dir = Path(mp4_path).parent  # .../M4ROOT/CLIP/ or .../PRIVATE/M4ROOT/CLIP/
    mediapro = clip_dir.parent / "MEDIAPRO.XML"
    if not mediapro.exists():
        mediapro = clip_dir.parent / "mediapro.xml"
    # Try parent's parent if PRIVATE structure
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
                return SONY_MODEL_MAP.get(kind, kind)
    except Exception:
        pass
    return None


# ARRI Camera_model → friendly label mapping
ARRI_MODEL_MAP = {
    # Ordered longest-first to prevent substring shadowing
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

# RED camera model keywords → friendly label
# RED embeds model info in .r3d metadata; Resolve exposes it via GetClipProperty()
RED_MODEL_MAP = {
    # Ordered longest-first to prevent substring shadowing
    "V-RAPTOR [X]": "V-Raptor X",
    "V-RAPTOR XL": "V-Raptor XL",
    "V-RAPTOR": "V-Raptor",
    "DSMC3": "DSMC3",
    "KOMODO-X": "Komodo-X",
    "KOMODO": "Komodo",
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

# Blackmagic camera model keywords → friendly label
# Resolve reports these via GetClipProperty()
BLACKMAGIC_MODEL_MAP = {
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
}


def detect_model_from_resolve_metadata(camera_str: str, cam_type: str) -> Optional[str]:
    """
    Try to identify a specific camera model from the camera name string
    reported by DaVinci Resolve's GetClipProperty().

    This handles cameras where we can't identify the model from sidecars
    (RED, Blackmagic) and also acts as a fallback for others.
    """
    if not camera_str:
        return None

    name = camera_str.strip()
    name_upper = name.upper()

    # RED: Resolve typically reports the sensor/body name
    if cam_type == "RED":
        for keyword, label in RED_MODEL_MAP.items():
            if keyword.upper() in name_upper:
                return label
        # If no specific model matched, return the raw string cleaned up
        if name:
            return name

    # Blackmagic: Resolve reports the full camera name
    if cam_type == "Blackmagic":
        for keyword, label in BLACKMAGIC_MODEL_MAP.items():
            if keyword.upper() in name_upper:
                return label
        if name:
            return name

    # For ARRI/Canon/Sony, sidecar-based detection is preferred,
    # but use Resolve metadata as fallback
    if cam_type == "ARRI":
        for keyword, label in ARRI_MODEL_MAP.items():
            if keyword.upper() in name_upper:
                return label
    if cam_type.startswith("Canon"):
        for keyword, label in CANON_MODEL_MAP.items():
            if keyword.upper() in name_upper:
                return label
    if cam_type == "Sony":
        for keyword, label in SONY_MODEL_MAP.items():
            if keyword.upper() in name_upper:
                return label

    return None

# Cache: ALE file path → camera model (avoid re-parsing)
_ale_cache: Dict[str, Optional[str]] = {}


def detect_arri_model_from_ale(clip_path: str) -> Optional[str]:
    """
    Read ARRI camera model from the ALE (Avid Log Exchange) file in the card folder.
    ALE is a tab-delimited file with Manufacturer and Camera_model columns.
    """
    clip_dir = Path(clip_path).parent
    # ALE file is in the same folder as clips, or one level up
    ale_file = None
    for search_dir in [clip_dir, clip_dir.parent]:
        for f in search_dir.iterdir():
            if f.suffix.lower() == '.ale':
                ale_file = f
                break
        if ale_file:
            break

    if not ale_file:
        return None

    ale_key = str(ale_file)
    if ale_key in _ale_cache:
        return _ale_cache[ale_key]

    try:
        with open(ale_file, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        # Find column headers and Camera_model index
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
                    _ale_cache[ale_key] = None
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
                        result = ARRI_MODEL_MAP.get(model, model)
                        _ale_cache[ale_key] = result
                        return result

        _ale_cache[ale_key] = None
    except Exception:
        _ale_cache[ale_key] = None
    return None


def detect_canon_model_from_crm(crm_path: str) -> Optional[str]:
    """
    Read Canon camera model from CRM (Cinema RAW Light) file header.
    The model name is embedded as a string in the first ~512 bytes.
    """
    try:
        import re
        with open(crm_path, 'rb') as f:
            data = f.read(512)
        strings = re.findall(b'Canon EOS [\\x20-\\x7e]+', data)
        if strings:
            model_name = strings[0].decode().replace('Canon ', '')
            return CANON_MODEL_MAP.get(model_name, model_name)
    except Exception:
        pass
    return None


def detect_canon_model_from_xml(mxf_path: str) -> Optional[str]:
    """
    Read Canon camera model from the XML sidecar alongside an MXF file.
    Canon creates matching XML files: B001C001_260310NO_CANON.XML for .MXF
    """
    xml_path = Path(mxf_path).with_suffix('.XML')
    if not xml_path.exists():
        xml_path = Path(mxf_path).with_suffix('.xml')
    if not xml_path.exists():
        return None

    try:
        import xml.etree.ElementTree as ET
        tree = ET.parse(str(xml_path))
        root = tree.getroot()
        # Handle namespace
        ns = {'canon': 'http://www.canon.com/ns/VideoClip'}
        model_el = root.find('.//canon:ModelName', ns)
        if model_el is None:
            # Try without namespace
            model_el = root.find('.//ModelName')
        if model_el is not None and model_el.text:
            model_name = model_el.text.strip()
            return CANON_MODEL_MAP.get(model_name, model_name)
    except Exception:
        pass

    # Fallback: check INDEX.MIF in the same CLIPS folder
    return _detect_canon_model_from_mif(mxf_path)


# Cache: CLIPS folder path → model from MIF (avoid re-reading per clip)
_mif_cache: Dict[str, Optional[str]] = {}


def _detect_canon_model_from_mif(mxf_path: str) -> Optional[str]:
    """
    Read Canon camera model from INDEX.MIF in the same CLIPS folder.
    MIF files contain the model as a null-terminated string after 'EOS'.
    Works for C400, R5, R5C, C500Mk2, and other Canon XF-AVC cameras
    where the XML sidecars use generic NewsML-G2 format without model info.
    """
    clips_dir = Path(mxf_path).parent
    cache_key = str(clips_dir)
    if cache_key in _mif_cache:
        return _mif_cache[cache_key]

    mif_path = clips_dir / "INDEX.MIF"
    if not mif_path.exists():
        _mif_cache[cache_key] = None
        return None

    try:
        with open(mif_path, 'rb') as f:
            # Read first 64KB — model string is in the header area
            data = f.read(65536)

        # Search for 'EOS ' (with trailing space) to reduce false positives
        # in binary data. Canon models are always "EOS <model>".
        idx = data.find(b'EOS ')
        if idx < 0:
            _mif_cache[cache_key] = None
            return None

        # Read null-terminated string starting at 'EOS', bounded to 100 bytes
        try:
            end = data.index(0, idx, idx + 100)
        except ValueError:
            end = idx + 30
        model_str = data[idx:end].decode('ascii', errors='ignore').strip()

        # Only accept if it matches a known Canon model
        if model_str and model_str in CANON_MODEL_MAP:
            result = CANON_MODEL_MAP[model_str]
            _mif_cache[cache_key] = result
            log.info(f"MIF detection: '{model_str}' → '{result}' from {mif_path}")
            return result
    except Exception as e:
        log.debug(f"MIF detection failed for {mif_path}: {e}")

    _mif_cache[cache_key] = None
    return None


# ============================================================================
# CARD SCANNING
# ============================================================================

def extract_card_id_from_filename(filename: str) -> Optional[str]:
    """
    Extract card ID from a clip filename.
    This is the source of truth — never trust folder names.

    Examples:
        A001C001_251104_ANRU.mxf → A001  (ARRI/Canon/Sony)
        B005C009_260305TK_CANON.MXF → B005
        A001_C001_0101AB.R3D → A001  (RED)
    """
    stem = Path(filename).stem
    # Standard pattern: A001C001... (ARRI, Canon, Sony)
    match = CLIP_CARD_PATTERN.match(stem)
    if match:
        return match.group(1).upper().replace('_', '')
    # RED pattern: A001_C001... (underscore separator)
    match = RED_CLIP_PATTERN.match(stem)
    if match:
        return match.group(1).upper().replace('_', '')
    return None


_ale_dir_cache: Dict[str, bool] = {}

def _check_for_ale_cached(directory: Path) -> bool:
    """Check if a directory contains .ale files, with caching."""
    key = str(directory)
    if key not in _ale_dir_cache:
        try:
            _ale_dir_cache[key] = any(
                f.suffix.lower() == '.ale' for f in directory.iterdir() if f.is_file()
            )
        except OSError:
            _ale_dir_cache[key] = False
    return _ale_dir_cache[key]


def classify_media_file(file_path: str) -> Optional[str]:
    """
    Classify a single media file by camera type based on its path structure,
    file extension, and naming conventions.

    Returns camera type string or None if the file is not recognized cinema camera media.

    Classification priority:
    1. Path structure (Canon CONTENTS/CLIPS, Sony M4ROOT/CLIP, etc.)
    2. Unique extensions (.r3d → RED, .braw → Blackmagic, .crm → Canon CRM, .ari → ARRI)
    3. Naming pattern + sidecar evidence (ARRI clips with ALE files)
    4. None for unrecognized files (random .mov/.mp4 files are NOT assumed to be camera media)
    """
    fp = Path(file_path)
    ext = fp.suffix.lower()
    parts = fp.parts  # full path components for structure detection

    # --- Unique extensions: unambiguous camera identification ---
    if ext == '.r3d':
        return "RED"
    if ext == '.braw':
        return "Blackmagic"
    if ext == '.ari':
        return "ARRI"
    if ext == '.crm':
        return "Canon_CRM"

    # --- Path structure detection: check ancestor directories ---
    # Join path parts for substring matching
    path_str = file_path

    # Canon XF-AVC: .../CONTENTS/CLIPS001/*.MXF
    if ext == '.mxf' and '/CONTENTS/CLIPS' in path_str:
        return "Canon_MXF"

    # Canon MP4 (DCIM structure): .../DCIM/.../*.MP4
    if ext == '.mp4' and '/DCIM/' in path_str:
        return "Canon_MP4"

    # Sony: .../M4ROOT/CLIP/*.MP4 or .../XDROOT/Clip/*.MXF
    if '/M4ROOT/CLIP/' in path_str or '/M4ROOT/clip/' in path_str:
        return "Sony"
    if '/XDROOT/Clip/' in path_str or '/XDROOT/clip/' in path_str:
        return "Sony"

    # --- ARRI: requires evidence beyond just .mxf/.mov extension ---
    if ext in ('.mxf', '.mov'):
        filename = fp.name
        # ARRI clips follow the pattern: A001C001_XXXXXX.mxf/mov
        # The card ID pattern (letter + 3-4 digits + C + 3-4 digits) is strong evidence
        if CLIP_CARD_PATTERN.match(fp.stem):
            # Check for ALE sidecar (definitive ARRI evidence)
            # Cache results per directory to avoid redundant iterdir() calls
            clip_dir = fp.parent
            has_ale = _check_for_ale_cached(clip_dir)
            if not has_ale and clip_dir.parent != clip_dir:
                has_ale = _check_for_ale_cached(clip_dir.parent)
            if has_ale:
                return "ARRI"

            # No ALE but has standard cinema clip naming — could be ARRI ProRes
            # Check if filename contains known non-ARRI markers
            name_upper = filename.upper()
            if '_CANON' in name_upper:
                # Canon clip that ended up outside its normal structure
                if ext == '.mxf':
                    return "Canon_MXF"
                return None
            if ext == '.mxf':
                # MXF with cinema naming but no ALE — likely ARRI but could be others
                # Accept it as ARRI (will be refined via ALE model detection later)
                return "ARRI"

        # .mov/.mxf without cinema naming pattern — check for Blackmagic Video Assist
        # before giving up. Video Assist recorders embed "blackmagic-design" metadata
        # in the MOV container and use "bmd0" as the ProRes encoder library ID.
        if ext == '.mov':
            if _check_blackmagic_mov(file_path):
                return "Blackmagic"

        return None

    return None


# Cache for Blackmagic MOV checks (file path → result)
_bmd_mov_cache: Dict[str, bool] = {}


def _check_blackmagic_mov(file_path: str) -> bool:
    """
    Check if a MOV file was recorded by a Blackmagic device by looking for
    'blackmagic-design' metadata tags in the file. These are stored in the
    moov/udta atoms which can be at the start or end of the file.

    Reads only the first and last 128KB — fast even on large files over network.
    """
    if file_path in _bmd_mov_cache:
        return _bmd_mov_cache[file_path]

    marker = b'blackmagic-design'
    chunk_size = 128 * 1024
    result = False

    try:
        file_size = os.path.getsize(file_path)
        with open(file_path, 'rb') as f:
            # Check start of file
            head = f.read(chunk_size)
            if marker in head:
                result = True
            elif file_size > chunk_size:
                # Check end of file (moov atom often at end)
                f.seek(-chunk_size, 2)
                tail = f.read(chunk_size)
                if marker in tail:
                    result = True
    except (OSError, IOError):
        pass

    _bmd_mov_cache[file_path] = result
    return result


def _find_card_folder(file_path: str, cam_type: str) -> str:
    """
    Determine the card folder for a classified media file.
    This is used for output routing (creating _Proxy sibling folders).

    For Canon MXF: the folder containing CONTENTS/ (e.g., CanonA001/)
    For Canon CRM: the folder containing CONTENTS/ or CRM/
    For Sony: the folder containing M4ROOT/ or PRIVATE/
    For ARRI: the grandparent of the clip (card root)
    For RED/Blackmagic: the parent of the clip
    """
    fp = Path(file_path)

    if cam_type == "Canon_MXF":
        # Walk up to find the folder that contains CONTENTS/
        for parent in fp.parents:
            if (parent / "CONTENTS").exists():
                return str(parent)
        return str(fp.parent)

    if cam_type == "Canon_CRM":
        for parent in fp.parents:
            if (parent / "CONTENTS").exists():
                return str(parent)
            if parent.name == "CRM":
                return str(parent.parent)
        return str(fp.parent)

    if cam_type == "Canon_MP4":
        for parent in fp.parents:
            if (parent / "DCIM").exists():
                return str(parent)
        return str(fp.parent)

    if cam_type == "Sony":
        for parent in fp.parents:
            if (parent / "M4ROOT").exists():
                return str(parent)
            if parent.name in ("M4ROOT", "XDROOT"):
                return str(parent.parent)
        return str(fp.parent)

    if cam_type == "ARRI":
        # ARRI clips are typically in CardID/CardIDXXXXXX/clip.mxf
        # The card folder is 2 levels up from the clip
        if fp.parent.parent != fp.parent:
            return str(fp.parent.parent)
        return str(fp.parent)

    # RED, Blackmagic, etc.
    return str(fp.parent)


def scan_input_folder(input_path: str) -> List[CardInfo]:
    """
    Scan an input folder for camera media files.

    Instead of guessing folder structure and working top-down, this does a
    bottom-up approach:
    1. Recursively find ALL video files under the input path
    2. Classify each file by camera type using path structure + file characteristics
    3. Extract card ID from each filename
    4. Group clips into cards by (camera_type, card_id)

    This handles any folder layout — deeply nested, flat, or unconventional —
    because classification is based on file properties, not folder naming.
    """
    input_dir = Path(input_path)
    if not input_dir.exists():
        log.error(f"Input path does not exist: {input_path}")
        return []

    # Folders to skip during recursive scan
    SKIP_FOLDER_NAMES = {'Transfer Logs', 'ascmhl', '.Spotlight-V100', '.fseventsd'}

    # Step 1: Recursively find and classify all media files
    classified_files = []  # list of (file_path, camera_type)

    for root, dirs, files in os.walk(input_dir):
        # Skip hidden dirs, proxy dirs, report dirs
        dirs[:] = [d for d in dirs if not d.startswith('.')
                   and not d.endswith('_Proxy')
                   and not d.endswith('_Reports')
                   and d not in SKIP_FOLDER_NAMES]
        dirs.sort()

        for filename in files:
            if filename.startswith('.'):
                continue
            ext = Path(filename).suffix.lower()
            if ext not in VIDEO_EXTENSIONS or ext in SKIP_EXTENSIONS:
                continue

            file_path = os.path.join(root, filename)
            cam_type = classify_media_file(file_path)

            if cam_type is not None:
                classified_files.append((file_path, cam_type))

    if not classified_files:
        log.info(f"No recognized camera media found in {input_path}")
        return []

    log.info(f"Found {len(classified_files)} media file(s), classifying...")

    # Step 2: Build clips with card IDs and refined camera types
    cards_by_id: Dict[str, CardInfo] = {}

    for file_path, cam_type in classified_files:
        fp = Path(file_path)
        filename = fp.name

        # Extract card ID from filename
        card_id = extract_card_id_from_filename(filename)
        if card_id is None:
            # Try Canon card folder pattern (CanonA001, CanonB005, CanonA_0003)
            for parent in fp.parents:
                canon_match = CANON_CARD_PATTERN.match(parent.name)
                if canon_match:
                    card_id = canon_match.group(1).upper().replace('_', '')
                    break
        if card_id is None:
            # Last resort: use the immediate parent folder name
            card_id = fp.parent.name.upper()[:4]

        # Determine the "card folder" — the most relevant ancestor for output routing
        # For Canon: the folder containing CONTENTS/ (e.g., CanonA001/)
        # For Sony: the folder containing M4ROOT/ (e.g., D001/)
        # For ARRI: the parent of the clip subfolder
        card_folder = _find_card_folder(file_path, cam_type)

        # Refine camera type from metadata
        if cam_type == "ARRI":
            model = detect_arri_model_from_ale(file_path)
            if model:
                cam_type = model
        elif cam_type.startswith("Canon") and fp.suffix.lower() == '.mxf':
            model = detect_canon_model_from_xml(file_path)
            if model:
                cam_type = model
        elif cam_type.startswith("Canon") and fp.suffix.lower() == '.crm':
            model = detect_canon_model_from_crm(file_path)
            if model:
                cam_type = model
        elif cam_type.startswith("Sony") and fp.suffix.lower() == '.mp4':
            model = detect_sony_model_from_mediapro(file_path)
            if model:
                cam_type = model

        clip = MediaClip(
            path=file_path,
            filename=filename,
            extension=fp.suffix.lower(),
            card_id=card_id,
            camera_type=cam_type,
            card_folder=card_folder,
        )

        # Group by composite key to avoid collisions
        composite_key = f"{cam_type}_{card_id}"
        if composite_key in cards_by_id:
            cards_by_id[composite_key].clips.append(clip)
        else:
            cards_by_id[composite_key] = CardInfo(
                card_id=card_id,
                camera_type=cam_type,
                camera_label=cam_type,
                card_folder=card_folder,
                clips=[clip],
            )

    cards = sorted(cards_by_id.values(), key=lambda c: (c.camera_type, c.card_id))

    # Check for already-proxied clips by scanning _Proxy folders
    _detect_existing_proxies(cards, input_dir)

    total_clips = sum(c.clip_count for c in cards)
    proxied_cards = sum(1 for c in cards if c.already_proxied)
    log.info(f"Found {len(cards)} cards with {total_clips} total clips"
             f" ({proxied_cards} already proxied)")
    return cards


def _detect_existing_proxies(cards: List[CardInfo], scan_dir: Path):
    """
    Check for existing proxy files in _Proxy folders.
    Looks for {CameraFolder}_Proxy directories at same level or parent level.
    Matches by filename stem (source .MXF/.CRM/.MP4 → proxy .mov/.mp4).
    """
    # Build a set of all existing proxy file stems from all _Proxy folders
    proxy_stems: Dict[str, set] = {}  # proxy_folder_name → set of stems

    # Search for _Proxy folders at scan_dir level and one level up
    search_dirs = [scan_dir]
    if scan_dir.parent != scan_dir:
        search_dirs.append(scan_dir.parent)

    for search_dir in search_dirs:
        if not search_dir.exists():
            continue
        for item in search_dir.iterdir():
            if item.is_dir() and item.name.endswith('_Proxy'):
                stems = set()
                for f in item.iterdir():
                    if f.is_file() and f.suffix.lower() in ('.mov', '.mp4'):
                        stems.add(f.stem)
                if stems:
                    # Key by the base name without _Proxy
                    base_name = item.name[:-6]  # strip "_Proxy"
                    proxy_stems[base_name] = stems
                    log.debug(f"Found {len(stems)} proxies in {item.name}")

    if not proxy_stems:
        return

    # For each card, check if its clips have matching proxies
    for card in cards:
        # Try to find the matching _Proxy folder
        # The proxy folder name is based on the camera type folder name
        # e.g., AlexaMini_Proxy, C300Mk3_Proxy, FX3_Proxy
        matched_stems = set()

        # Check all proxy folders for matches
        for proxy_base, stems in proxy_stems.items():
            for clip in card.clips:
                clip_stem = Path(clip.filename).stem
                if clip_stem in stems:
                    matched_stems.add(clip_stem)

        card.proxied_count = len(matched_stems)
        if card.proxied_count >= card.clip_count and card.clip_count > 0:
            card.already_proxied = True


# ============================================================================
# FOOTAGE REORGANIZATION
# ============================================================================

# Common drive name suffixes to strip when inferring job name
_DRIVE_NAME_SUFFIXES = re.compile(
    r'\s*[-_ ]*(backup|master|copy|archive|working|bak|dupe|clone)\s*$',
    re.IGNORECASE,
)

# Reel/roll pattern: A001, B002, C003 etc. at start of folder name
_REEL_PATTERN = re.compile(r'^([A-Z]\d{3,4})', re.IGNORECASE)

# Sound roll pattern: "Sound Roll 001" etc.
_SOUND_ROLL_PATTERN = re.compile(r'^Sound Roll\s+(\d+)', re.IGNORECASE)

# Date patterns found in folder names
_DATE_UNDERSCORE = re.compile(r'(\d{4})_(\d{2})_(\d{2})')  # 2026_03_31
_DATE_COMPACT = re.compile(r'(20\d{6})')                     # 20260331

# Sound Devices recorder patterns in folder names
_SD_RECORDER_PATTERN = re.compile(
    r'\b(833|633|688|664|mixpre[- ]?\d+|scorpio)\b', re.IGNORECASE
)

# Tentacle TrackE pattern
_TRACKE_PATTERN = re.compile(r'\b(track\s*e)\b', re.IGNORECASE)

# Audio extensions
AUDIO_EXTENSIONS = {'.wav', '.bwf', '.aif', '.aiff', '.mp3'}


@dataclass
class ReorgMove:
    """A single move operation in a reorganization plan."""
    source: str          # absolute path to source folder (card folder or audio folder)
    destination: str     # absolute path to destination folder
    media_type: str      # "video" or "audio"
    camera_model: str    # e.g., "C400", "833"
    reel: str            # e.g., "B001", "Sound Roll 001"
    date: str            # YYYYMMDD
    file_count: int      # number of files in the folder tree


@dataclass
class ReorgPlan:
    """Complete reorganization plan."""
    job_name: str
    root_path: str       # where the reorganized structure will be created
    moves: List[ReorgMove] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "job_name": self.job_name,
            "root_path": self.root_path,
            "moves": [
                {
                    "source": m.source,
                    "destination": m.destination,
                    "media_type": m.media_type,
                    "camera_model": m.camera_model,
                    "reel": m.reel,
                    "date": m.date,
                    "file_count": m.file_count,
                }
                for m in self.moves
            ],
            "warnings": self.warnings,
        }


def detect_job_name(input_path: str) -> str:
    """
    Try to infer a job name from the volume name or top-level folder.
    Strips common suffixes like 'Backup', 'Master', etc.
    """
    p = Path(input_path).resolve()

    # If input is on an external volume, use the volume name
    parts = p.parts
    if len(parts) >= 3 and parts[1] == "Volumes":
        volume_name = parts[2]
        cleaned = _DRIVE_NAME_SUFFIXES.sub('', volume_name).strip()
        if cleaned:
            return cleaned

    # Otherwise use the top-level folder name provided
    cleaned = _DRIVE_NAME_SUFFIXES.sub('', p.name).strip()
    return cleaned or p.name


def _count_files_in_tree(path: str) -> int:
    """Count all files recursively in a directory."""
    count = 0
    for _, _, files in os.walk(path):
        count += len(files)
    return count


def _extract_date_from_ancestors(path: Path) -> Optional[str]:
    """
    Walk up from a path looking for a date in folder names.
    Returns YYYYMMDD format or None.
    """
    for parent in itertools.chain([path], path.parents):
        name = parent.name
        # Try YYYY_MM_DD format
        m = _DATE_UNDERSCORE.search(name)
        if m:
            return f"{m.group(1)}{m.group(2)}{m.group(3)}"
        # Try YYYYMMDD format
        m = _DATE_COMPACT.search(name)
        if m:
            return m.group(1)
    return None



def _detect_recorder_model(audio_folder: Path) -> str:
    """
    Detect audio recorder model from folder names or metadata.
    Walks through ancestor and child folder names looking for known recorder patterns.
    """
    # Check the folder itself and ancestors
    search_names = [audio_folder.name] + [p.name for p in audio_folder.parents]

    for name in search_names:
        m = _SD_RECORDER_PATTERN.search(name)
        if m:
            return m.group(1).replace('-', '').replace(' ', '')
        m = _TRACKE_PATTERN.search(name)
        if m:
            return "TrackE"

    # Check child folders (recorder card often named like "833 SD1")
    try:
        for child in audio_folder.iterdir():
            if child.is_dir():
                m = _SD_RECORDER_PATTERN.search(child.name)
                if m:
                    return m.group(1).replace('-', '').replace(' ', '')
                m = _TRACKE_PATTERN.search(child.name)
                if m:
                    return "TrackE"
    except OSError:
        pass

    # Check for SDINFO.JSON in subdirectories
    for root, dirs, files in os.walk(str(audio_folder)):
        if "SDINFO.JSON" in files or "SDINFO.json" in files:
            # Sound Devices recorder — model is often in parent folder name
            sd_folder = Path(root).parent
            m = _SD_RECORDER_PATTERN.search(sd_folder.name)
            if m:
                return m.group(1).replace('-', '').replace(' ', '')
            return "SoundDevices"
        # Don't recurse too deep — prune subdirs instead of breaking
        if len(Path(root).relative_to(audio_folder).parts) > 3:
            dirs[:] = []

    return "Unknown_Recorder"


def _find_audio_folders(
    input_path: str,
    exclude_paths: Optional[List[str]] = None,
) -> List[dict]:
    """
    Scan for audio folders containing WAV/BWF files.
    exclude_paths: list of absolute paths to skip (e.g., video card folders).
    Returns list of dicts with keys: path, recorder_model, reel, date, file_count
    """
    results = []
    input_dir = Path(input_path).resolve()
    exclude_resolved = [Path(p).resolve() for p in (exclude_paths or [])]

    # Walk the tree looking for directories that contain audio files
    audio_dirs: set = set()

    for root, dirs, files in os.walk(input_path):
        root_path = Path(root).resolve()

        # Skip hidden dirs, proxy dirs, report dirs
        dirs[:] = [d for d in dirs
                   if not d.startswith('.')
                   and not d.endswith('_Proxy')
                   and not d.endswith('_Reports')]

        # Skip directories inside excluded paths (video card trees)
        if any(root_path == ep or root_path.is_relative_to(ep)
               for ep in exclude_resolved):
            dirs[:] = []
            continue

        has_audio = any(
            os.path.splitext(f)[1].lower() in AUDIO_EXTENSIONS
            for f in files
        )
        if has_audio:
            audio_dirs.add(root)

    # For each audio directory, find the highest-level folder that represents
    # a logical audio "card" — walk up until we find a reel/roll folder
    processed_roots: set = set()

    for audio_dir in sorted(audio_dirs):
        audio_path = Path(audio_dir).resolve()

        # Find the "card root" — the roll folder or the highest folder
        # that's still within the input path and contains audio
        card_root = audio_path
        for parent in audio_path.parents:
            if parent == input_dir or not parent.is_relative_to(input_dir):
                break
            # Check if this parent has a sound-roll or reel-like name
            if (_SOUND_ROLL_PATTERN.match(parent.name)
                    or _REEL_PATTERN.match(parent.name)):
                card_root = parent
                break
            # Also check for recorder model in folder name (e.g., "833 SD1")
            if _SD_RECORDER_PATTERN.search(parent.name):
                card_root = parent
                break

        # Skip if already processed as part of a higher-level folder
        skip = False
        for p in processed_roots:
            p_path = Path(p)
            if card_root == p_path or card_root.is_relative_to(p_path):
                skip = True
                break
        if skip:
            continue
        processed_roots.add(str(card_root))

        # Extract metadata
        recorder = _detect_recorder_model(card_root)
        date = _extract_date_from_ancestors(card_root)
        reel_match = _SOUND_ROLL_PATTERN.match(card_root.name)
        if reel_match:
            reel = f"Sound Roll {reel_match.group(1)}"
        else:
            reel_match = _REEL_PATTERN.match(card_root.name)
            reel = reel_match.group(1).upper() if reel_match else card_root.name

        results.append({
            "path": str(card_root),
            "recorder_model": recorder,
            "reel": reel,
            "date": date,
            "file_count": _count_files_in_tree(str(card_root)),
            "is_mp3_card": False,
        })

    return results


def build_reorganize_plan(
    input_path: str,
    cards: List[CardInfo],
    job_name: Optional[str] = None,
) -> ReorgPlan:
    """
    Build a reorganization plan from scan results.
    Does NOT move anything — just computes source → destination mappings.
    """
    input_dir = Path(input_path).resolve()

    if not job_name:
        job_name = detect_job_name(input_path)

    plan = ReorgPlan(
        job_name=job_name,
        root_path=str(input_dir / job_name),
    )

    # --- Video cards ---
    for card in cards:
        card_path = Path(card.card_folder)
        date = _extract_date_from_ancestors(card_path)

        # Reel: always use the card ID from the camera's own metadata.
        # DIT folder names (e.g., "B001_...") can contradict the camera's
        # actual unit designation (e.g., CanonA_0003 → card A, not B).
        # The card ID is authoritative because it comes from the camera itself.
        reel = card.card_id

        if not date:
            # Fallback: use modification time of first clip
            if card.clips:
                try:
                    mtime = os.path.getmtime(card.clips[0].path)
                    date = datetime.fromtimestamp(mtime).strftime('%Y%m%d')
                except OSError:
                    pass

        if not date:
            date = "Unknown_Date"
            plan.warnings.append(
                f"Could not determine date for card {card.card_id} "
                f"({card.camera_type}). Using '{date}'."
            )

        camera_model = card.camera_label or card.camera_type

        # Card folder goes directly under camera model — the card folder name
        # already contains the reel identity (e.g., CanonA_0003).
        camera_dir = input_dir / job_name / date / "Videos" / camera_model
        dest = camera_dir / card_path.name
        file_count = _count_files_in_tree(str(card_path))

        plan.moves.append(ReorgMove(
            source=str(card_path),
            destination=str(dest),
            media_type="video",
            camera_model=camera_model,
            reel=reel,
            date=date,
            file_count=file_count,
        ))

        # Look for associated report folders (ShotPut, Silverstack, etc.)
        # Only move the card-level report (sibling of the card folder itself).
        # Wrapper-level reports (e.g., B001_jobname_date_Reports) are left in
        # place — they belong to the DIT's offload job, not the camera card.
        reports_folder = card_path.parent / f"{card_path.name}_Reports"
        if reports_folder.is_dir():
            report_dest = camera_dir / reports_folder.name
            plan.moves.append(ReorgMove(
                source=str(reports_folder),
                destination=str(report_dest),
                media_type="video",
                camera_model=camera_model,
                reel=reel,
                date=date,
                file_count=_count_files_in_tree(str(reports_folder)),
            ))

    # --- Audio folders (exclude video card paths to avoid double-targeting) ---
    video_card_paths = [str(Path(c.card_folder)) for c in cards]
    audio_folders = _find_audio_folders(input_path, exclude_paths=video_card_paths)

    # MP3-only folders from a recorder's second SD card won't have recorder
    # clues in their path. Match them to a known recorder on the same date.
    # First pass: collect known recorders by date.
    known_by_date: Dict[str, str] = {}
    for af in audio_folders:
        if af["recorder_model"] != "Unknown_Recorder" and af["date"]:
            known_by_date.setdefault(af["date"], af["recorder_model"])

    # Second pass: fix unknowns and build moves.
    for af in audio_folders:
        if af["recorder_model"] == "Unknown_Recorder" and af["date"]:
            all_mp3 = all(
                os.path.splitext(f)[1].lower() == '.mp3'
                for root, _, files in os.walk(af["path"])
                for f in files if not f.startswith('.')
            )
            if all_mp3 and af["date"] in known_by_date:
                af["recorder_model"] = known_by_date[af["date"]]
                af["is_mp3_card"] = True

    for af in audio_folders:
        date = af["date"] or "Unknown_Date"
        if not af["date"]:
            plan.warnings.append(
                f"Could not determine date for audio folder "
                f"'{Path(af['path']).name}'. Using '{date}'."
            )

        audio_path = Path(af["path"])
        audio_dir = input_dir / job_name / date / "Audio" / af["recorder_model"]
        # MP3 companion cards get a descriptive folder name instead of
        # the original (often just a date like "2026_03_31")
        if af["is_mp3_card"]:
            dest_name = f"{af['recorder_model']} MP3"
            reel = dest_name
        else:
            dest_name = audio_path.name
            reel = af["reel"]
        dest = audio_dir / dest_name

        plan.moves.append(ReorgMove(
            source=af["path"],
            destination=str(dest),
            media_type="audio",
            camera_model=af["recorder_model"],
            reel=reel,
            date=date,
            file_count=af["file_count"],
        ))

        # Audio report folders — sibling of the audio card folder only
        reports_folder = audio_path.parent / f"{audio_path.name}_Reports"
        if reports_folder.is_dir():
            report_dest = audio_dir / reports_folder.name
            plan.moves.append(ReorgMove(
                source=str(reports_folder),
                destination=str(report_dest),
                media_type="audio",
                camera_model=af["recorder_model"],
                reel=af["reel"],
                date=date,
                file_count=_count_files_in_tree(str(reports_folder)),
            ))

    # --- Validate no duplicate destinations ---
    seen_dests: Dict[str, str] = {}  # dest → source that claimed it
    for move in plan.moves:
        if move.destination in seen_dests:
            # Disambiguate with a counter suffix
            base_dest = move.destination
            counter = 2
            while move.destination in seen_dests:
                move.destination = f"{base_dest}_{counter}"
                counter += 1
            plan.warnings.append(
                f"Destination conflict: '{Path(move.source).name}' "
                f"renamed to '{Path(move.destination).name}' to avoid collision."
            )
        seen_dests[move.destination] = move.source

    return plan


def _verify_same_filesystem(source: str, destination: str) -> bool:
    """Check that source and destination are on the same filesystem."""
    # Create the destination parent if needed to check the filesystem
    dest_check = Path(destination)
    while not dest_check.exists():
        dest_check = dest_check.parent
    return os.stat(source).st_dev == os.stat(str(dest_check)).st_dev


def _remove_empty_dirs(root_dir: str, ignore_files: set = frozenset()):
    """Walk bottom-up and remove directories that contain only ignorable files.
    Removes the root_dir itself if it ends up empty."""
    for dirpath, dirnames, filenames in os.walk(root_dir, topdown=False):
        significant = [f for f in filenames if f not in ignore_files]
        # Check actual children on disk — dirnames from os.walk may be stale
        # after we've already removed child dirs in earlier iterations
        try:
            actual_children = [
                d for d in os.listdir(dirpath)
                if d not in ignore_files and os.path.isdir(os.path.join(dirpath, d))
            ]
        except OSError:
            continue
        if significant or actual_children:
            continue
        try:
            for f in filenames:
                os.remove(os.path.join(dirpath, f))
            os.rmdir(dirpath)
        except OSError:
            pass


def execute_reorganize(
    plan: ReorgPlan,
    progress_callback: Optional[callable] = None,
) -> dict:
    """
    Execute a reorganization plan.
    1. Validates all moves
    2. Creates empty directory structure
    3. Moves card folders via os.rename (atomic on same filesystem)
    4. Cleans up empty directories
    5. Writes operation log

    Returns dict with 'success', 'moves_completed', 'errors', 'log_path'.
    """

    errors = []
    completed_moves = []
    log_entries = []

    # --- Validation ---
    for move in plan.moves:
        if not os.path.isdir(move.source):
            errors.append(f"Source not found: {move.source}")
            continue

        if os.path.exists(move.destination):
            errors.append(
                f"Destination already exists: {move.destination}"
            )
            continue

        if not _verify_same_filesystem(move.source, move.destination):
            errors.append(
                f"Cross-filesystem move not supported: "
                f"{move.source} → {move.destination}"
            )

    if errors:
        return {
            "success": False,
            "moves_completed": 0,
            "errors": errors,
            "log_path": None,
        }

    # --- Create empty directory structure ---
    for move in plan.moves:
        dest_parent = os.path.dirname(move.destination)
        os.makedirs(dest_parent, exist_ok=True)

    # --- Execute moves ---
    total = len(plan.moves)
    for i, move in enumerate(plan.moves):
        try:
            os.rename(move.source, move.destination)
            completed_moves.append(move)
            log_entries.append({
                "timestamp": datetime.now().isoformat(),
                "action": "move",
                "source": move.source,
                "destination": move.destination,
                "media_type": move.media_type,
                "camera_model": move.camera_model,
                "reel": move.reel,
                "date": move.date,
                "file_count": move.file_count,
            })
            if progress_callback:
                progress_callback({
                    "step": i + 1,
                    "total": total,
                    "action": "moved",
                    "source": os.path.basename(move.source),
                    "destination": move.destination,
                    "media_type": move.media_type,
                })
        except OSError as e:
            err_msg = f"Failed to move {move.source}: {e}"
            errors.append(err_msg)
            log.error(err_msg)
            # Don't abort — continue with remaining moves
            log_entries.append({
                "timestamp": datetime.now().isoformat(),
                "action": "error",
                "source": move.source,
                "destination": move.destination,
                "error": str(e),
            })

    # --- Clean up empty directories ---
    # Can't use _remove_empty_dirs here because we need to skip the reorg root
    # (destination tree) and track which dirs were cleaned for the undo log.
    input_dir = Path(plan.root_path).parent
    reorg_root = Path(plan.root_path)
    cleaned_dirs = []
    for dirpath, dirnames, filenames in os.walk(str(input_dir), topdown=False):
        dp = Path(dirpath)
        if dp == input_dir or dp == reorg_root or dp.is_relative_to(reorg_root):
            continue
        significant = [f for f in filenames if f != '.DS_Store']
        # Check actual children on disk — dirnames may be stale after earlier removals
        try:
            actual_children = [
                d for d in os.listdir(dirpath)
                if d != '.DS_Store' and os.path.isdir(os.path.join(dirpath, d))
            ]
        except OSError:
            continue
        if significant or actual_children:
            continue
        try:
            for f in filenames:
                os.remove(os.path.join(dirpath, f))
            os.rmdir(dirpath)
            cleaned_dirs.append(dirpath)
        except OSError:
            pass

    # --- Write operation log ---
    log_path = os.path.join(plan.root_path, "_reorganize_log.json")
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        log_data = {
            "timestamp": datetime.now().isoformat(),
            "job_name": plan.job_name,
            "root_path": plan.root_path,
            "moves": log_entries,
            "cleaned_dirs": cleaned_dirs,
            "errors": errors,
        }
        with open(log_path, 'w') as f:
            json.dump(log_data, f, indent=2)
    except OSError as e:
        log.error(f"Failed to write reorganize log: {e}")
        log_path = None

    return {
        "success": len(errors) == 0,
        "moves_completed": len(completed_moves),
        "total_moves": total,
        "errors": errors,
        "log_path": log_path,
    }


def undo_reorganize(
    log_path: str,
    progress_callback: Optional[callable] = None,
) -> dict:
    """
    Undo a reorganization by reading its log and reversing all moves.
    1. Reads _reorganize_log.json
    2. Moves folders back: destination → source (recreating parent dirs as needed)
    3. Removes the now-empty reorganized directory structure

    Returns dict with 'success', 'moves_completed', 'total_moves', 'errors'.
    """
    if not os.path.isfile(log_path):
        return {
            "success": False,
            "moves_completed": 0,
            "total_moves": 0,
            "errors": [f"Log file not found: {log_path}"],
        }

    with open(log_path, 'r') as f:
        log_data = json.load(f)

    moves = [m for m in log_data.get("moves", []) if m.get("action") == "move"]
    cleaned_dirs = log_data.get("cleaned_dirs", [])
    reorg_root = log_data.get("root_path", "")

    errors = []

    # --- Recreate directories that were removed during the original reorg ---
    # Sort shallowest-first so parent dirs are created before children
    for d in sorted(cleaned_dirs, key=lambda p: len(Path(p).parts)):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            errors.append(f"Failed to recreate directory {d}: {e}")

    # --- Reverse the moves (destination → source) ---
    total = len(moves)
    completed = 0
    for i, move in enumerate(moves):
        src = move["destination"]
        dst = move["source"]
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.rename(src, dst)
            completed += 1
        except OSError as e:
            errors.append(f"Failed to restore {src} → {dst}: {e}")

        if progress_callback:
            progress_callback({
                "step": i + 1,
                "total": total,
                "action": "restored",
                "source": os.path.basename(dst),
                "destination": dst,
                "media_type": move.get("media_type", ""),
            })

    # --- Clean up the reorganized directory structure ---
    if reorg_root and os.path.isdir(reorg_root):
        _remove_empty_dirs(reorg_root, ignore_files={'.DS_Store', '_reorganize_log.json'})

    return {
        "success": len(errors) == 0,
        "moves_completed": completed,
        "total_moves": total,
        "errors": errors,
        "log_path": None,
    }


# ============================================================================
# PRE-FLIGHT CHECKS
# ============================================================================

@dataclass
class PreflightResult:
    """Result of pre-flight validation."""
    ok: bool = True
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    disk_space_needed_gb: float = 0
    disk_space_available_gb: float = 0
    estimated_render_time_min: float = 0

    def add_warning(self, msg: str):
        self.warnings.append(msg)

    def add_error(self, msg: str):
        self.errors.append(msg)
        self.ok = False


def estimate_proxy_size(clips: List[MediaClip], bitrate_kbps: int) -> float:
    """Estimate total proxy output size in GB."""
    total_duration_sec = sum(c.duration_sec or 0 for c in clips)
    # Video: bitrate * duration
    video_bytes = (bitrate_kbps * 1000 / 8) * total_duration_sec
    # Audio: estimate ~256 kbps per channel AAC
    avg_channels = 4  # conservative estimate
    audio_bytes = (256 * 1000 / 8) * avg_channels * total_duration_sec
    total_gb = (video_bytes + audio_bytes) / (1024 ** 3)
    return total_gb


def run_preflight_checks(cards: List[CardInfo], output_path: str,
                          source_path: str, bitrate: int) -> PreflightResult:
    """Run pre-flight validation before rendering."""
    result = PreflightResult()

    # Check output directory is writable (test on parent, don't create the dir itself)
    output_dir = Path(output_path)
    test_dir = output_dir.parent if not output_dir.exists() else output_dir
    try:
        test_file = test_dir / ".write_test"
        test_file.write_text("test")
        test_file.unlink()
    except Exception as e:
        result.add_error(f"Output directory is not writable: {output_path} ({e})")

    # Check source ≠ output (same drive check)
    try:
        source_mount = os.stat(source_path).st_dev
        output_mount = os.stat(output_path).st_dev
        if source_mount == output_mount:
            result.add_warning(
                "Source and output are on the same drive. "
                "Performance may be reduced — consider using separate drives."
            )
    except Exception:
        pass

    # Check disk space
    try:
        stat = shutil.disk_usage(output_path)
        result.disk_space_available_gb = stat.free / (1024 ** 3)
    except Exception:
        pass

    # Check for duplicate proxies already in output — skip already-proxied clips
    # Check both the specified output_dir AND per-camera _Proxy folders
    all_proxy_stems = set()

    # Collect from specified output dir
    if output_dir.exists() and output_dir.is_dir():
        all_proxy_stems.update(
            f.stem for f in output_dir.iterdir()
            if f.is_file() and f.suffix.lower() in {'.mov', '.mp4'}
        )

    # Collect from per-camera _Proxy folders (sibling of camera type folders)
    for card in cards:
        cam_folder = _find_camera_type_folder(card)
        if cam_folder:
            proxy_folder = Path(cam_folder).parent / f"{Path(cam_folder).name}_Proxy"
            if proxy_folder.exists() and proxy_folder.is_dir():
                all_proxy_stems.update(
                    f.stem for f in proxy_folder.iterdir()
                    if f.is_file() and f.suffix.lower() in {'.mov', '.mp4'}
                )

    if all_proxy_stems:
        for card in cards:
            incoming = set(Path(c.filename).stem for c in card.clips)
            overlap = incoming & all_proxy_stems
            if overlap:
                card.clips = [c for c in card.clips
                              if Path(c.filename).stem not in all_proxy_stems]
                result.add_warning(
                    f"{card.camera_type} {card.card_id}: Skipping {len(overlap)} clip(s) — "
                    f"proxies already exist"
                )
        # Remove cards with no remaining clips
        empty_cards = [c for c in cards if not any(True for cl in c.clips)]
        for ec in empty_cards:
            cards.remove(ec)

    # Estimate disk space needed
    all_clips = [c for card in cards for c in card.clips ]
    result.disk_space_needed_gb = estimate_proxy_size(all_clips, bitrate)
    if result.disk_space_available_gb > 0:
        if result.disk_space_needed_gb > result.disk_space_available_gb * 0.9:
            result.add_error(
                f"Insufficient disk space: need ~{result.disk_space_needed_gb:.1f} GB, "
                f"only {result.disk_space_available_gb:.1f} GB available"
            )

    # No clips at all
    total_clips = sum(c.clip_count for c in cards)
    if total_clips == 0:
        result.add_error("No valid media clips found in any card")

    return result


# ============================================================================
# RESOLVE INTEGRATION
# ============================================================================

def setup_resolve_env():
    """Set up Python path for Resolve scripting API."""
    api_path = os.environ.get(
        "RESOLVE_SCRIPT_API",
        "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
    )
    modules = os.path.join(api_path, "Modules")
    if modules not in sys.path:
        sys.path.insert(0, modules)

    lib_path = os.environ.get(
        "RESOLVE_SCRIPT_LIB",
        "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"
    )
    lib_dir = os.path.dirname(lib_path)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)


def connect_to_resolve():
    """Connect to running Resolve instance. Returns resolve object or None."""
    setup_resolve_env()
    try:
        import DaVinciResolveScript as dvr
    except ImportError:
        log.error(
            "Cannot import DaVinciResolveScript. "
            "Ensure Resolve is installed and PYTHONPATH is set."
        )
        return None

    resolve = dvr.scriptapp("Resolve")
    if resolve is None:
        log.error("Cannot connect to Resolve. Is it running?")
        return None

    log.info(f"Connected to DaVinci Resolve {resolve.GetVersionString()}")
    return resolve


def read_clip_properties(resolve, clips: List[MediaClip]) -> List[MediaClip]:
    """
    Import clips into a temp Resolve project to read their properties,
    then clean up. Returns clips with populated metadata.
    """
    pm = resolve.GetProjectManager()
    temp_name = f"_proxy_scan_{datetime.now().strftime('%H%M%S')}"

    project = pm.CreateProject(temp_name)
    if not project:
        log.error("Could not create temp project to scan clips")
        return clips

    pool = project.GetMediaPool()
    root = pool.GetRootFolder()
    pool.SetCurrentFolder(root)

    # Import all clips
    paths = [c.path for c in clips]
    imported = pool.ImportMedia(paths)

    if not imported:
        log.warning("No clips could be imported into Resolve")
        pm.CloseProject(project)
        pm.DeleteProject(temp_name)
        return clips

    # Read properties from each imported clip
    # Build a filename → clip mapping for reliable matching
    clip_map = {c.filename: c for c in clips}

    for mp_item in imported:
        props = mp_item.GetClipProperty()
        if not props:
            continue

        # Match by filename
        item_name = mp_item.GetName()
        clip = clip_map.get(item_name)
        if not clip:
            # Try with common variations
            for key in clip_map:
                if Path(key).stem == Path(item_name).stem:
                    clip = clip_map[key]
                    break
        if not clip:
            continue

        # Parse resolution
        res = props.get("Resolution", "")
        if "x" in str(res):
            parts = str(res).split("x")
            try:
                clip.width = int(parts[0].strip())
                clip.height = int(parts[1].strip())
            except (ValueError, IndexError):
                pass

        # Parse frame rate
        fps_str = str(props.get("FPS", props.get("Video FPS", "")))
        fps_str = re.sub(r'[^0-9.]', '', fps_str)
        try:
            clip.fps = float(fps_str) if fps_str else None
        except ValueError:
            pass

        # Parse audio channels
        try:
            ch = props.get("Audio Ch", props.get("Audio Channels", ""))
            clip.audio_channels = int(str(ch).strip()) if ch else None
        except (ValueError, TypeError):
            pass

        # Parse duration
        try:
            dur = props.get("Duration", "")
            # Duration might be in frames or timecode — try frames first
            frames = props.get("Frames", "")
            if frames and clip.fps:
                clip.duration_sec = int(str(frames)) / clip.fps
            elif dur:
                # Try parsing as seconds
                clip.duration_sec = float(str(dur))
        except (ValueError, TypeError):
            pass

        # Codec
        clip.codec = str(props.get("Video Codec", props.get("Codec", "")))

        # Camera model from Resolve metadata — refine the camera type.
        # Prefer "Camera Type" (full model like "Canon EOS C400") over
        # "Camera #" (often just the unit letter like "A").
        camera = props.get("Camera Type", "") or props.get("Camera #", "")
        if camera:
            camera_str = str(camera).strip()
            refined = detect_model_from_resolve_metadata(camera_str, clip.camera_type)
            if refined:
                clip.camera_type = refined
            elif clip.camera_type in CAMERA_STRUCTURES:
                # Only use the raw Resolve string when camera_type is still
                # a generic classification (e.g., "Canon_MXF", "ARRI").
                # If sidecar/MIF detection already refined it to a specific
                # model like "C400", don't overwrite it.
                clip.camera_type = camera_str

    # Cleanup temp project
    pool.DeleteClips(imported)
    pm.CloseProject(project)
    pm.DeleteProject(temp_name)

    return clips


def _find_camera_type_folder(card: CardInfo) -> str:
    """
    Find the camera type folder for proxy output routing.
    Returns the folder that should get a _Proxy sibling.
    e.g., Videos/AlexaMini/... → Videos/AlexaMini
    e.g., Videos/C300Mk3/... → Videos/C300Mk3
    e.g., Videos/FX3/... → Videos/FX3
    """
    if not card.clips:
        return card.card_folder

    # Find the camera type folder by looking for a folder that has
    # or would have a _Proxy sibling. The camera type folder is identified
    # as the highest-level folder that contains camera-specific content.

    # Use card_folder as starting point — it's where clips were found.
    # card_folder is set by process_potential_card to the folder passed in.
    card_folder = Path(card.card_folder)

    # Check if card_folder itself is the camera type folder
    # (this happens when scanning from camera type level, e.g., scan C300Mk3/)
    # In that case, card_folder IS the camera type folder.

    # When scanning from Videos/, children are tried as cards.
    # For Canon: C300Mk3 fails → CanonB001 succeeds → card_folder = C300Mk3 (the child tried)
    #   Wait, actually process_potential_card is called on CanonB001 (grandchild) not C300Mk3
    # For ARRI: AlexaMini succeeds → card_folder = AlexaMini
    # For Sony: FX3 fails → D001 succeeds → card_folder = FX3 (child) or D001 (grandchild)?

    # The safest approach: walk up from card_folder, checking if siblings include _Proxy folders
    # or if the parent has _Proxy children for other camera types.
    current = card_folder
    while current != current.parent:
        parent = current.parent
        # Check if parent contains other _Proxy folders (sign we're at camera type level)
        try:
            siblings = [d.name for d in parent.iterdir() if d.is_dir()]
        except OSError:
            break
        has_proxy_siblings = any(s.endswith('_Proxy') for s in siblings)
        if has_proxy_siblings:
            return str(current)
        # Check if parent name is a common project folder name
        if parent.name.lower() in ('videos', 'source', 'footage', 'media', 'raw'):
            return str(current)
        current = parent

    return str(card_folder)


def build_timeline_specs(cards: List[CardInfo]) -> List[TimelineSpec]:
    """
    Group clips into timeline specs.
    Each card becomes one timeline, unless a card has mixed specs.
    """
    specs = []

    for card in cards:
        active_clips = [c for c in card.clips ]
        if not active_clips:
            continue

        # Group by (width, height, fps, audio_channels)
        groups: Dict[tuple, List[MediaClip]] = defaultdict(list)
        for clip in active_clips:
            key = (
                clip.width or 0,
                clip.height or 0,
                clip.fps or 0,
                clip.audio_channels or 0,
            )
            groups[key].append(clip)

        is_mixed = len(groups) > 1
        if is_mixed:
            log.warning(
                f"Card {card.card_id} has {len(groups)} different specs — "
                f"creating separate timelines"
            )

        # Determine camera type folder from clip paths
        # Walk up from card_folder to find the camera type parent
        # e.g., .../Videos/C300Mk3/CanonB001 → .../Videos/C300Mk3
        # e.g., .../Videos/AlexaMini/C001R3HC/C001R3HC → .../Videos/AlexaMini
        camera_folder = _find_camera_type_folder(card)

        for (w, h, fps, ach), group_clips in groups.items():
            spec = TimelineSpec(
                card_id=card.card_id,
                camera_label=card.camera_label,
                width=w,
                height=h,
                fps=fps,
                audio_channels=ach,
                clips=group_clips,
                is_mixed=is_mixed,
                camera_folder=camera_folder,
            )
            specs.append(spec)

    specs.sort(key=lambda s: s.timeline_name)
    return specs


def render_proxies(resolve, specs: List[TimelineSpec], output_base: str,
                   bitrate: int = 0, auto_render: bool = False,
                   progress_callback=None) -> List[RenderResult]:
    """
    Create Resolve project, timelines, and render jobs for proxy transcoding.

    Workflow matches Josh's Loom walkthrough:
    1. Create bin per card
    2. Import clips into bin
    3. Create timeline from clips (named same as card)
    4. Switch to Deliver, load Premiere XML preset
    5. Set codec H.264, render at source res, restrict bitrate, uncheck unique names
    6. Set output to {CameraType}_Proxy folder
    7. Add to render queue
    """
    pm = resolve.GetProjectManager()
    project_name = f"Proxy_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    project = pm.CreateProject(project_name)
    if not project:
        # Project name might already exist — try with a suffix
        project_name = f"{project_name}_{os.getpid()}"
        project = pm.CreateProject(project_name)
    if not project:
        log.error(f"Could not create project '{project_name}'")
        return []

    pool = project.GetMediaPool()
    root = pool.GetRootFolder()
    results = []
    # Track total frames per timeline for render FPS calculation
    timeline_frames: Dict[str, int] = {}

    for spec in specs:
        log.info(
            f"Processing {spec.timeline_name} ({spec.camera_label}): "
            f"{len(spec.clips)} clips, {spec.width}x{spec.height} @ {spec.fps}fps, "
            f"{spec.audio_channels}ch audio"
        )

        result = RenderResult(
            timeline_name=spec.timeline_name,
            card_id=spec.card_id,
            camera_label=spec.camera_label,
            output_dir="",
            source_clip_count=len(spec.clips),
        )

        # Use per-spec bitrate or auto-suggest
        job_bitrate = bitrate if bitrate > 0 else spec.suggested_bitrate

        # Create bin
        bin_folder = pool.AddSubFolder(root, spec.timeline_name)
        if not bin_folder:
            for sf in root.GetSubFolderList():
                if sf.GetName() == spec.timeline_name:
                    bin_folder = sf
                    break
        if not bin_folder:
            bin_folder = root

        pool.SetCurrentFolder(bin_folder)

        # Import clips
        clip_paths = [c.path for c in spec.clips]
        imported = pool.ImportMedia(clip_paths)
        if not imported:
            result.error = "Failed to import media"
            results.append(result)
            continue

        # Create timeline from all clips (handle name collisions)
        tl_name = spec.timeline_name
        timeline = pool.CreateTimelineFromClips(tl_name, imported)
        if not timeline:
            # Timeline name might already exist — try with suffix
            tl_name = f"{spec.timeline_name}_{datetime.now().strftime('%H%M%S')}"
            timeline = pool.CreateTimelineFromClips(tl_name, imported)
        if not timeline:
            result.error = f"Failed to create timeline '{spec.timeline_name}'"
            results.append(result)
            continue

        # Set timeline settings to match source
        timeline.SetSetting("useCustomSettings", "1")
        timeline.SetSetting("timelineResolutionWidth", str(spec.width))
        timeline.SetSetting("timelineResolutionHeight", str(spec.height))
        timeline.SetSetting("timelineFrameRate", str(spec.fps))

        project.SetCurrentTimeline(timeline)

        # Capture total frame count for FPS calculation during render
        try:
            start_frame = timeline.GetStartFrame()
            end_frame = timeline.GetEndFrame()
            total = (end_frame or 0) - (start_frame or 0)
            log.info(f"  Timeline '{tl_name}': frames {start_frame}-{end_frame} = {total} total")
            if total > 0:
                timeline_frames[tl_name] = total
        except Exception as e:
            log.warning(f"  Could not get frame count for '{tl_name}': {e}")

        # Determine output directory: per-spec if camera_folder differs from output_base,
        # otherwise use output_base directly
        if spec.camera_folder:
            # Derive output: sibling of camera folder with _Proxy suffix
            # e.g., Videos/AlexaMini → Videos/AlexaMini_Proxy
            cam_folder = Path(spec.camera_folder)
            proxy_dir = str(cam_folder.parent / f"{cam_folder.name}_Proxy")
        else:
            proxy_dir = output_base
        os.makedirs(proxy_dir, exist_ok=True)
        result.output_dir = proxy_dir

        # Load Premiere XML preset
        presets = project.GetRenderPresetList()
        for preset in (presets or []):
            if "premiere" in str(preset).lower():
                project.LoadRenderPreset(preset)
                break

        # Set format: QuickTime / H.264
        project.SetCurrentRenderFormatAndCodec("mov", "H264")

        # Individual clips mode
        project.SetCurrentRenderMode(0)

        # Render settings
        project.SetRenderSettings({
            "SelectAllFrames": True,
            "TargetDir": proxy_dir,
            "ExportVideo": True,
            "ExportAudio": True,
            "FormatWidth": spec.width,
            "FormatHeight": spec.height,
            "FrameRate": spec.fps,
            "AudioCodec": "aac",
            "NetworkOptimization": True,
            "UseUniqueFilenames": False,
        })

        # Set bitrate AFTER other settings to prevent preset from overriding
        # Per Resolve docs: 0=automatic, [1->MAX]=bitrate in kbps
        project.SetRenderSettings({"VideoQuality": job_bitrate})

        # Add to render queue
        job_id = project.AddRenderJob()
        if job_id:
            log.info(
                f"  Queued: {spec.timeline_name} -> {proxy_dir}/ "
                f"({job_bitrate} kbps, {spec.audio_channels}ch AAC)"
            )
            result.success = True
        else:
            result.error = "Failed to add render job"

        results.append(result)

    # Save project
    pm.SaveProject()

    # Summary
    queued = sum(1 for r in results if r.success)
    failed = sum(1 for r in results if not r.success)
    log.info(f"\n{'='*60}")
    log.info(f"RENDER QUEUE: {queued} jobs queued, {failed} failed")
    log.info(f"Project: {project_name}")
    log.info(f"{'='*60}")

    # Auto-render if requested
    if auto_render and queued > 0:
        log.info("Starting render...")
        project.StartRendering(isInteractiveMode=False)

        import time
        max_wait = 28800  # 8 hour safety timeout
        elapsed = 0
        last_pct = -1
        stall_time = 0
        total_jobs = len([r for r in results if r.success])
        render_start_time = time.time()
        # Track per-job start times for completion duration
        job_start_times: Dict[str, float] = {}

        while project.IsRenderingInProgress():
            # Get overall progress across all jobs — single pass, cache status
            jobs = project.GetRenderJobList()
            current_pct = 0
            completed_jobs = 0
            active_timeline = ""
            job_details = []
            all_done = True

            for job in (jobs or []):
                job_id = job.get("JobId", "")
                status = project.GetRenderJobStatus(job_id)
                tl_name = job.get("TimelineName", "")
                if not status:
                    all_done = False
                    continue

                pct = status.get("CompletionPercentage", 0)
                state = status.get("JobStatus", "")
                eta_job_ms = status.get("EstimatedTimeRemainingInMs", 0)

                if state == "Complete":
                    completed_jobs += 1
                    # Calculate time taken from tracked start time
                    started = job_start_times.get(tl_name, render_start_time)
                    time_taken = time.time() - started
                    job_details.append({
                        "name": tl_name, "status": "complete",
                        "pct": 100, "time_taken_s": round(time_taken, 1),
                    })
                elif state == "Rendering":
                    all_done = False
                    active_timeline = tl_name

                    # Track when this job started rendering
                    if tl_name not in job_start_times:
                        job_start_times[tl_name] = time.time()

                    # Weighted progress: completed jobs + current job progress
                    if total_jobs > 0:
                        current_pct = int(((completed_jobs + pct / 100.0) / total_jobs) * 100)
                    else:
                        current_pct = pct

                    # Calculate render FPS using Resolve's own ETA estimate
                    # fps = frames_remaining / eta_seconds — matches Resolve's display
                    render_fps = 0
                    total_frames = timeline_frames.get(tl_name, 0)
                    now = time.time()

                    if total_frames > 0 and pct > 0 and eta_job_ms > 0:
                        frames_remaining = total_frames * ((100 - pct) / 100.0)
                        eta_seconds = eta_job_ms / 1000.0
                        if eta_seconds > 0:
                            render_fps = frames_remaining / eta_seconds
                    job_elapsed = now - job_start_times[tl_name]

                    job_details.append({
                        "name": tl_name, "status": "rendering",
                        "pct": pct, "time_taken_s": round(job_elapsed, 1),
                        "render_fps": round(render_fps, 1) if render_fps > 0 else None,
                    })
                elif state in ("Failed", "Cancelled"):
                    job_details.append({
                        "name": tl_name, "status": "failed", "pct": 0,
                    })
                else:
                    all_done = False
                    job_details.append({
                        "name": tl_name, "status": "queued", "pct": 0,
                    })

            # Estimate time remaining (suppress until 5% to avoid wild swings)
            elapsed_render = time.time() - render_start_time
            eta_seconds = None
            if current_pct >= 5 and current_pct < 100:
                total_estimated = elapsed_render / (current_pct / 100.0)
                eta_seconds = max(0, total_estimated - elapsed_render)

            # Call progress callback with rich data
            if progress_callback:
                clip_info = f"Job {completed_jobs + 1}/{total_jobs}"
                if active_timeline:
                    clip_info = f"{active_timeline} ({completed_jobs + 1}/{total_jobs})"
                progress_callback(current_pct, f"Rendering: {current_pct}% — {clip_info}",
                                  job_details=job_details, eta_seconds=eta_seconds)

            # Check if all jobs are done (determined in single pass above)
            if all_done and jobs:
                log.info("All render jobs complete")
                if progress_callback:
                    progress_callback(100, "All render jobs complete",
                                      job_details=job_details, eta_seconds=0)
                break

            # Detect stall (same percentage for >5 minutes)
            if current_pct == last_pct:
                stall_time += 2
            else:
                stall_time = 0
                last_pct = current_pct

            if stall_time > 300 and current_pct >= 95:
                log.info(f"Render appears complete (stalled at {current_pct}%)")
                if progress_callback:
                    progress_callback(100, "Render complete",
                                      job_details=job_details, eta_seconds=0)
                break

            elapsed += 2
            if elapsed > max_wait:
                log.warning("Render timeout — check Resolve")
                break

            time.sleep(2)

        log.info("Rendering complete!")

        # Post-render: clean up XML artifacts and verify
        for i, result in enumerate(results):
            if result.success and result.output_dir:
                results[i] = _post_render_cleanup(result)

    return results


def _post_render_cleanup(result: RenderResult) -> RenderResult:
    """Clean up after rendering: delete XML artifacts, count output files."""
    output_dir = Path(result.output_dir)
    if not output_dir.exists():
        return result

    # Count output media files
    output_files = [
        f for f in output_dir.iterdir()
        if f.is_file() and f.suffix.lower() in {'.mov', '.mp4'}
    ]
    result.output_clip_count = len(output_files)

    # Delete XML artifacts from Premiere XML preset
    xml_files = list(output_dir.glob("*.xml"))
    for xf in xml_files:
        try:
            xf.unlink()
            result.xml_files_cleaned += 1
        except Exception as e:
            log.warning(f"Could not delete XML artifact {xf.name}: {e}")

    # Verify clip count matches
    if result.output_clip_count != result.source_clip_count:
        log.warning(
            f"  {result.timeline_name}: Output count mismatch! "
            f"Expected {result.source_clip_count}, got {result.output_clip_count}"
        )

    return result


# ============================================================================
# RENDER LOG
# ============================================================================

def write_render_log(results: List[RenderResult], output_path: str,
                     cards: List[CardInfo], specs: List[TimelineSpec]):
    """Write a human-readable render log to the output directory."""
    log_path = os.path.join(output_path, f"render_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")

    lines = [
        f"Proxy Transcode Log",
        f"{'='*60}",
        f"Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Cards processed: {len(cards)}",
        f"Timelines created: {len(specs)}",
        f"",
    ]

    for result in results:
        status = "✅ OK" if result.success else f"❌ FAILED: {result.error}"
        lines.append(f"Card: {result.card_id} ({result.camera_label})")
        lines.append(f"  Timeline: {result.timeline_name}")
        lines.append(f"  Status: {status}")
        lines.append(f"  Source clips: {result.source_clip_count}")
        lines.append(f"  Output clips: {result.output_clip_count}")
        lines.append(f"  Output dir: {result.output_dir}")
        if result.xml_files_cleaned:
            lines.append(f"  XML artifacts removed: {result.xml_files_cleaned}")
        lines.append("")

    try:
        with open(log_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines))
        log.info(f"Render log: {log_path}")
    except Exception as e:
        log.warning(f"Could not write render log: {e}")


# ============================================================================
# MAIN WORKFLOW
# ============================================================================

def run_proxy_workflow(input_path: str, output_path: str = None,
                       bitrate: int = 0, dry_run: bool = False,
                       auto_render: bool = False, project_name: str = None):
    """
    Main entry point for proxy transcoding workflow.
    """
    print(f"\n{'='*60}")
    print(f"  RESOLVE PROXY TRANSCODE v{__version__}")
    print(f"{'='*60}")
    print(f"  Source: {input_path}")
    if output_path:
        print(f"  Output: {output_path}")
    bitrate_label = f"{bitrate} kbps" if bitrate > 0 else "auto"
    print(f"  Bitrate: {bitrate_label}")
    print(f"{'='*60}\n")

    # Step 1: Scan for cards
    log.info("Scanning for camera cards...")
    cards = scan_input_folder(input_path)

    if not cards:
        log.error("No camera cards found. Check your input path.")
        return False

    # Print card summary
    for card in cards:
        log.info(f"  {card.card_id} ({card.camera_type}) — {card.clip_count} clips")

    # Step 2: Connect to Resolve and read clip properties
    if not dry_run:
        resolve = connect_to_resolve()
        if not resolve:
            return False

        log.info("\nReading clip properties from Resolve...")
        all_clips = [c for card in cards for c in card.clips]
        read_clip_properties(resolve, all_clips)

        # Update camera labels from metadata
        for card in cards:
            for clip in card.clips:
                if clip.width and clip.fps:
                    log.info(
                        f"    {clip.filename}: {clip.width}x{clip.height} "
                        f"@ {clip.fps}fps, {clip.audio_channels}ch"
                    )
    else:
        resolve = None

    # Step 3: Build timeline specs
    specs = build_timeline_specs(cards)

    if not specs:
        log.error("No valid timeline specs could be built.")
        return False

    print(f"\n--- Timeline Plan ---")
    for spec in specs:
        br = bitrate if bitrate > 0 else spec.suggested_bitrate
        print(
            f"  {spec.timeline_name}: {spec.width}x{spec.height} @ {spec.fps}fps, "
            f"{spec.audio_channels}ch → {spec.camera_label}_Proxy/ ({br} kbps)"
        )

    # Determine output path
    if not output_path:
        # Default: sibling _Proxy folders next to source
        output_path = input_path
        log.info(f"\n  Output: proxy folders alongside source in {output_path}")

    # Step 4: Pre-flight checks
    if not dry_run:
        log.info("\nRunning pre-flight checks...")
        preflight = run_preflight_checks(cards, output_path, input_path, bitrate or 8000)

        for w in preflight.warnings:
            log.warning(f"  ⚠️  {w}")
        for e in preflight.errors:
            log.error(f"  ❌ {e}")

        if not preflight.ok:
            log.error("Pre-flight checks failed. Fix errors above and try again.")
            return False

        if preflight.disk_space_needed_gb > 0:
            log.info(
                f"  Estimated output size: {preflight.disk_space_needed_gb:.1f} GB "
                f"(available: {preflight.disk_space_available_gb:.1f} GB)"
            )

    if dry_run:
        print(f"\n{'='*60}")
        print(f"  DRY RUN COMPLETE — {len(specs)} timeline(s) would be created")
        print(f"{'='*60}")
        return True

    # Step 5: Render
    results = render_proxies(
        resolve, specs, output_path,
        bitrate=bitrate, auto_render=auto_render
    )

    return all(r.success for r in results)


# ============================================================================
# CLI
# ============================================================================

def main():
    parser = argparse.ArgumentParser(
        description="Automated proxy transcoding via DaVinci Resolve",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s /Volumes/Backup/20260305_Cerebras
  %(prog)s /Volumes/Backup/20260305_Cerebras --output /Volumes/Master/Proxies
  %(prog)s /Volumes/Backup/20260305_Cerebras --render
  %(prog)s /Volumes/Backup/20260305_Cerebras --dry-run
  %(prog)s /Volumes/Backup/A001  # single card
        """
    )

    parser.add_argument("input", help="Path to card folder, camera folder, or shoot-date folder")
    parser.add_argument("--output", "-o", help="Output base path (default: next to source)")
    parser.add_argument("--bitrate", "-b", type=int, default=0,
                        help="Video bitrate in kbps (default: auto based on resolution/fps)")
    parser.add_argument("--render", "-r", action="store_true",
                        help="Start rendering immediately after setup")
    parser.add_argument("--dry-run", "-n", action="store_true",
                        help="Scan and plan only — don't touch Resolve")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Verbose logging")

    args = parser.parse_args()

    # Setup logging
    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(message)s",
        handlers=[logging.StreamHandler()],
    )

    success = run_proxy_workflow(
        input_path=args.input,
        output_path=args.output,
        bitrate=args.bitrate,
        dry_run=args.dry_run,
        auto_render=args.render,
    )

    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
