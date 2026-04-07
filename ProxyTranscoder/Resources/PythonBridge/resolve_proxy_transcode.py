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
# Matches: A001C001..., B005C009..., C005C001...
CLIP_CARD_PATTERN = re.compile(r'^([A-Z]\d{3,4})C\d{3,4}', re.IGNORECASE)

# Canon card folder prefix pattern: "Canon" + card ID
CANON_CARD_PATTERN = re.compile(r'^Canon([A-Z]\d{3,4})$', re.IGNORECASE)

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
    "EOS C300 Mark III": "C300Mk3",
    "EOS C300 Mark II": "C300Mk2",
    "EOS C500 Mark II": "C500Mk2",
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
    "ALEXA Mini": "Alexa Mini",
    "ALEXA Mini LF": "Alexa Mini LF",
    "ALEXA 35": "Alexa 35",
    "ALEXA SXT": "Alexa SXT",
    "ALEXA SXT W": "Alexa SXT W",
    "ALEXA LF": "Alexa LF",
    "ALEXA": "Alexa",
    "AMIRA": "Amira",
    "ALEXA65": "Alexa 65",
}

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
    return None


# ============================================================================
# CARD SCANNING
# ============================================================================

def extract_card_id_from_filename(filename: str) -> Optional[str]:
    """
    Extract card ID from a clip filename.
    This is the source of truth — never trust folder names.

    Examples:
        A001C001_251104_ANRU.mxf → A001
        B005C009_260305TK_CANON.MXF → B005
        C005C001_260302AX.MP4 → C005
    """
    stem = Path(filename).stem
    match = CLIP_CARD_PATTERN.match(stem)
    if match:
        return match.group(1).upper()
    return None


def detect_camera_from_folder(card_path: Path) -> Optional[str]:
    """Detect camera type from folder structure markers."""
    for cam_type, info in CAMERA_STRUCTURES.items():
        for marker in info.get("folder_markers", []):
            if (card_path / marker).exists():
                return cam_type
    return None


def find_media_files_in_card(card_path: Path) -> List[Tuple[str, str]]:
    """
    Find all media files in a card folder.
    Returns list of (file_path, camera_type) tuples.
    """
    results = []
    card_path = Path(card_path)

    # Try each camera structure's glob patterns
    for cam_type, info in CAMERA_STRUCTURES.items():
        for pattern in info.get("media_paths", []):
            matches = list(card_path.glob(pattern))
            for match in matches:
                if match.is_file() and match.suffix.lower() in VIDEO_EXTENSIONS:
                    results.append((str(match), cam_type))

    # Deduplicate (a file might match multiple patterns)
    seen = set()
    unique = []
    for path, cam_type in results:
        if path not in seen:
            seen.add(path)
            unique.append((path, cam_type))

    # If nothing found via known structures, try globs one level deeper
    # (handles case where scan path is the camera type folder, e.g. C300Mk3/)
    if not unique:
        for subfolder in sorted(card_path.iterdir()) if card_path.is_dir() else []:
            if not subfolder.is_dir() or subfolder.name.startswith('.'):
                continue
            for cam_type, info in CAMERA_STRUCTURES.items():
                for pattern in info.get("media_paths", []):
                    matches = list(subfolder.glob(pattern))
                    for match in matches:
                        if match.is_file() and match.suffix.lower() in VIDEO_EXTENSIONS:
                            if str(match) not in seen:
                                seen.add(str(match))
                                unique.append((str(match), cam_type))

    # Final fallback: recursive search for any video files
    if not unique:
        for root, dirs, files in os.walk(card_path):
            dirs[:] = [d for d in dirs if not d.startswith('.')]
            for f in files:
                ext = Path(f).suffix.lower()
                if ext in VIDEO_EXTENSIONS and ext not in SKIP_EXTENSIONS:
                    fpath = os.path.join(root, f)
                    if fpath not in seen:
                        seen.add(fpath)
                        unique.append((fpath, "Unknown"))

    return sorted(unique, key=lambda x: x[0])


def scan_input_folder(input_path: str) -> List[CardInfo]:
    """
    Scan an input folder for camera cards.
    Handles multiple levels of nesting:
    - Direct card folder (A001, CanonB005)
    - Camera type folder containing cards (C300Mk3/CanonB004, C300Mk3/CanonB005)
    - Shoot date folder containing camera types containing cards
    """
    input_dir = Path(input_path)
    if not input_dir.exists():
        log.error(f"Input path does not exist: {input_path}")
        return []

    cards_by_id: Dict[str, CardInfo] = {}

    def process_potential_card(folder: Path):
        """Try to process a folder as a camera card."""
        media_files = find_media_files_in_card(folder)
        if not media_files:
            return False

        # Group files by card ID (extracted from filenames)
        clips_by_card: Dict[str, List[MediaClip]] = defaultdict(list)

        for file_path, cam_type in media_files:
            filename = Path(file_path).name
            card_id = extract_card_id_from_filename(filename)

            if card_id is None:
                # Can't determine card from filename — use folder name
                folder_name = folder.name
                canon_match = CANON_CARD_PATTERN.match(folder_name)
                if canon_match:
                    card_id = canon_match.group(1).upper()
                else:
                    card_id = folder_name.upper()[:4]

            # Refine camera type from metadata
            if cam_type == "ARRI":
                model = detect_arri_model_from_ale(file_path)
                if model:
                    cam_type = model
            elif cam_type.startswith("Canon") and Path(file_path).suffix.lower() == '.mxf':
                model = detect_canon_model_from_xml(file_path)
                if model:
                    cam_type = model
            elif cam_type.startswith("Canon") and Path(file_path).suffix.lower() == '.crm':
                model = detect_canon_model_from_crm(file_path)
                if model:
                    cam_type = model
            elif cam_type.startswith("Sony") and Path(file_path).suffix.lower() == '.mp4':
                model = detect_sony_model_from_mediapro(file_path)
                if model:
                    cam_type = model

            clip = MediaClip(
                path=file_path,
                filename=filename,
                extension=Path(file_path).suffix.lower(),
                card_id=card_id,
                camera_type=cam_type,
                card_folder=str(folder),
            )
            clips_by_card[card_id].append(clip)

        for card_id, clips in clips_by_card.items():
            cam_type = clips[0].camera_type
            # Use composite key to avoid collisions (e.g., ARRI C001 vs C500Mk2 C001)
            composite_key = f"{cam_type}_{card_id}"
            if composite_key in cards_by_id:
                # Append clips to existing card
                cards_by_id[composite_key].clips.extend(clips)
            else:
                cards_by_id[composite_key] = CardInfo(
                    card_id=card_id,
                    camera_type=cam_type,
                    camera_label=cam_type,  # Will be refined later
                    card_folder=str(folder),
                    clips=clips,
                )
        return True

    # Check if input folder is a parent folder (contains camera type subfolders, not a single card)
    KNOWN_CAMERA_FOLDERS = {
        'alexamini', 'alexa', 'arri', 'amira',
        'c300mk3', 'c300mk2', 'c500mk2', 'c400', 'c200', 'c70', 'r5c',
        'fx3', 'fx6', 'fx30', 'a7siii', 'venice', 'sony',
        'red', 'komodo', 'raptor', 'dsmc3',
        'blackmagic', 'bmpcc', 'ursa',
    }
    child_dirs = [c.name for c in input_dir.iterdir() if c.is_dir() and not c.name.startswith('.')] if input_dir.is_dir() else []
    has_proxy_children = any(d.endswith('_Proxy') for d in child_dirs)
    has_multiple_camera_folders = sum(1 for d in child_dirs if d.lower() in KNOWN_CAMERA_FOLDERS) >= 2
    is_parent_folder = has_proxy_children or has_multiple_camera_folders

    # Try the input folder itself as a card (only if it doesn't look like a parent folder)
    if not is_parent_folder and process_potential_card(input_dir):
        pass
    else:
        # Try immediate children as cards
        for child in sorted(input_dir.iterdir()):
            if not child.is_dir() or child.name.startswith('.'):
                continue
            # Skip _Proxy, _Reports, and Transfer Logs folders
            if child.name.endswith('_Proxy') or child.name.endswith('_Reports'):
                continue
            if child.name in ('Transfer Logs', 'ascmhl'):
                continue

            if not process_potential_card(child):
                # Try grandchildren (camera type → card folders)
                for grandchild in sorted(child.iterdir()):
                    if not grandchild.is_dir() or grandchild.name.startswith('.'):
                        continue
                    if grandchild.name.endswith('_Proxy') or grandchild.name.endswith('_Reports'):
                        continue
                    if grandchild.name in ('Transfer Logs', 'ascmhl'):
                        continue
                    process_potential_card(grandchild)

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

        # Camera label from metadata
        camera = props.get("Camera #", props.get("Camera Type", ""))
        if camera:
            clip.camera_type = str(camera)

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
        while project.IsRenderingInProgress():
            # Get overall progress across all jobs
            jobs = project.GetRenderJobList()
            current_pct = 0
            completed_jobs = 0
            active_timeline = ""
            for job in (jobs or []):
                status = project.GetRenderJobStatus(job.get("JobId", ""))
                if status:
                    pct = status.get("CompletionPercentage", 0)
                    state = status.get("JobStatus", "")
                    if state == "Complete":
                        completed_jobs += 1
                    elif state == "Rendering":
                        active_timeline = job.get("TimelineName", "")
                        # Weighted progress: completed jobs + current job progress
                        if total_jobs > 0:
                            current_pct = int(((completed_jobs + pct / 100.0) / total_jobs) * 100)
                        else:
                            current_pct = pct
                        print(f"\r  Rendering: {current_pct}%", end="", flush=True)
            
            # Call progress callback if provided
            if progress_callback and current_pct > 0:
                clip_info = f"Job {completed_jobs + 1}/{total_jobs}"
                if active_timeline:
                    clip_info = f"{active_timeline} ({completed_jobs + 1}/{total_jobs})"
                progress_callback(current_pct, f"Rendering: {current_pct}% — {clip_info}")
            
            # Check if all jobs are actually complete
            all_done = True
            for job in (jobs or []):
                jstatus = project.GetRenderJobStatus(job.get("JobId", ""))
                if jstatus and jstatus.get("JobStatus") not in ("Complete", "Failed", "Cancelled"):
                    all_done = False
                    break
            if all_done and jobs:
                log.info(f"\n  All render jobs complete")
                if progress_callback:
                    progress_callback(100, "All render jobs complete")
                break
            
            # Detect stall (same percentage for >5 minutes)
            if current_pct == last_pct:
                stall_time += 2
            else:
                stall_time = 0
                last_pct = current_pct
            
            if stall_time > 300 and current_pct >= 95:
                log.info(f"\n  Render appears complete (stalled at {current_pct}%)")
                if progress_callback:
                    progress_callback(100, "Render complete")
                break
            
            elapsed += 2
            if elapsed > max_wait:
                log.warning("\n  Render timeout — check Resolve")
                break
            
            time.sleep(2)

        print()  # newline after progress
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
