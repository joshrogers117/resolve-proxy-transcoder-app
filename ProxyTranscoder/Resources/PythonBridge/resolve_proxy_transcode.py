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
import csv
import json
import itertools
import shutil
import subprocess
import argparse
import logging
import time
from pathlib import Path
from collections import defaultdict
from typing import Optional, List, Tuple, Dict
from datetime import datetime, timedelta

__version__ = "2.0.0"

# Import evidence-fusion detection architecture
from detectors import (
    DetectionEvidence,
    CameraDetectionResult,
    classify_media_file as _classify_media_file,
    add_resolve_evidence as _add_resolve_evidence,
    CLIP_CARD_PATTERN,
    RED_CLIP_PATTERN,
    CANON_CARD_PATTERN,
    PHOTO_EXTENSIONS,
    in_camera_proxy_reason,
    in_camera_proxy_source_stem,
    IN_CAMERA_PROXY_EXTENSIONS,
)

# Local container metadata (resolution / fps / codec / audio) read at scan time
# without Resolve (see media_probe.py)
from media_probe import (
    probe_media_metadata,
    probe_sidecar_metadata,
    PROBE_EXTENSIONS,
    SIDECAR_PROBE_EXTENSIONS,
)

# Render format / codec / bitrate profiles (see output_profiles.py)
from output_profiles import (
    PROXY_OUTPUT_EXTENSIONS,
    OutputProfile,
    ProfileError,
    ProfileUnverifiable,
    apply_to_project as _apply_output_profile,
    auto_bitrate_kbps,
    MAPPED_AUDIO_CHANNEL_MODES,
    build_audio_mapping,
    default_profile,
    estimate_output_gb,
    expected_proxy_stem,
    find_sidecar_lut,
    output_dimensions,
    resolve_for_project as _resolve_profile_for_project,
    static_resolution as _static_profile_resolution,
    with_fixed_bitrate,
)

# Is a proxy file finished, and how long is it? (see proxy_verify.py)
from proxy_verify import probe_proxy, duration_matches, fps_matches

# Shared constants, sanitize_label and the dataclasses (see models.py), and the
# Resolve connection / render loop (see resolve_backend.py). Everything is
# re-exported here so existing ``resolve_proxy_transcode.X`` users keep working.
import models as _models
import resolve_backend as _resolve_backend
from models import *  # noqa: F401,F403
from models import (  # private names * doesn't carry
    _CATCH_ALL_EXCLUDED_EXTENSIONS, _SANITIZE_ALLOWED, _SANITIZE_WS_RUN,
    _SANITIZE_CTRL, _SANITIZE_MAX_LEN,
)
from resolve_backend import *  # noqa: F401,F403
from resolve_backend import (  # private names * doesn't carry
    _current_project_name, _reopen_project, _NTSC_BASES, _format_resolve_fps,
    _set_setting, _TIMELINE_FPS_TOLERANCE, _read_timeline_fps,
    _apply_timeline_settings, _create_source_timeline, _select_premiere_preset,
    _staging_dir_name, _clear_staging, _item_name, _embedded_audio_channels,
    _apply_audio_mapping, _timeline_item_path, _set_item_lut, _names_text,
    _apply_luts, _aspect_differs, _apply_pad_scaling, _open_render_project,
    _media_by_stem, _delete_xml, _post_render_cleanup,
    _resolve_lut_root, _rel_inside, _render_proxies,
)

# ============================================================================
# LOGGING
# ============================================================================

log = logging.getLogger("proxy-transcode")




# Scan-time subtree-drop warnings (finding #47). os.walk swallows directory
# listing errors (permission denied, I/O error on a flaky drive) and silently
# skips that subtree — a data-COMPLETENESS hazard for irreplaceable footage.
# We collect those failures here during scan and surface them at preflight so
# the user learns the scan may be incomplete instead of seeing a false success.
# Reset at the start of every scan; read (and serialized into warnings) by
# run_preflight_checks.
_LAST_SCAN_WARNINGS: List[str] = []


def get_scan_warnings() -> List[str]:
    """Return the subtree-drop warnings recorded by the most recent scan."""
    return list(_LAST_SCAN_WARNINGS)


# In-camera proxies the most recent scan recognized and LEFT OUT of the clip
# list (folder → {"count", "reason"}). Surfaced to the UI so skipping them is
# visible, never silent — see detectors.in_camera_proxy_reason.
_LAST_SCAN_IN_CAMERA_PROXIES: Dict[str, dict] = {}


def get_scan_in_camera_proxies() -> List[dict]:
    """Folders of in-camera proxies the most recent scan skipped, sorted by path:
    ``[{"folder", "count", "reason"}]``."""
    return [
        {"folder": folder, "count": info["count"], "reason": info["reason"]}
        for folder, info in sorted(_LAST_SCAN_IN_CAMERA_PROXIES.items())
    ]



# ============================================================================
# CAMERA MODEL DETECTION (delegated to detectors.py)
# ============================================================================
# All model maps, sidecar parsing, and detection functions have been moved to
# detectors.py as per-brand detector modules. The classify_media_file() dispatcher
# in detectors.py handles evidence fusion and confidence scoring.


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


# Generic camera-structure folder names that are identical on every card, so
# they can never identify one (M4). A card_id is never derived from these.
STRUCTURAL_FOLDER_NAMES = frozenset({
    "CLIP", "CLIPS", "VIDEO", "M4ROOT", "XDROOT", "CONTENTS", "DCIM",
    "PRIVATE", "SUB", "STREAM", "AVCHD", "BDMV",
})


def _card_id_from_folder(card_folder: Path, fallback: Path) -> Optional[str]:
    """Card id from the card folder's name, walking up past generic structure
    names (M4ROOT, CLIP, ...). Uses `fallback`'s name only when every nearby
    ancestor is structural."""
    named = card_folder
    for _ in range(4):
        if named.name and named.name.upper() not in STRUCTURAL_FOLDER_NAMES:
            break
        if named.parent == named:
            break
        named = named.parent
    if not named.name or named.name.upper() in STRUCTURAL_FOLDER_NAMES:
        named = fallback
    cleaned = re.sub(r'[^A-Za-z0-9]+', '', named.name).upper()
    return (cleaned or named.name.upper())[:32] or None


def _p2_card_root(file_path: Path) -> Optional[Path]:
    """The P2 card root (the folder holding CONTENTS/) for a file directly in
    CONTENTS/VIDEO, else None."""
    parent = file_path.parent
    if parent.name.upper() == "VIDEO" and parent.parent.name.upper() == "CONTENTS":
        return parent.parent.parent
    return None


def _is_p2_contents_dir(path: Path) -> bool:
    """True for a P2 CONTENTS/ folder: named CONTENTS and holding VIDEO/ (the
    Canon XF CONTENTS/ holds CLIPSnnn/ instead, and isn't one)."""
    if path.name.upper() != "CONTENTS":
        return False
    try:
        return any(d.is_dir() and d.name.upper() == "VIDEO" for d in path.iterdir())
    except OSError:
        return False


def _is_p2_companion_dir(path) -> bool:
    """True when `path` is (or is inside) a P2 CONTENTS/{AUDIO,CLIP,ICON,PROXY,
    VOICE} folder whose CONTENTS/ also holds VIDEO/."""
    p = Path(path)
    for cur in (p, *p.parents):
        if cur.name.upper() in P2_COMPANION_DIRS and _is_p2_contents_dir(cur.parent):
            return True
        if cur.name.upper() == "CONTENTS":
            break
    return False


# What may sit beside DCIM/ at a camera card root (casefolded). Anything else
# (another camera's folder, an audio roll, a Notes folder) means the folder
# holding DCIM/ is NOT one card, and DCIM/ itself is used as the card.
_DCIM_CARD_ROOT_COMPANIONS = frozenset({
    "dcim", "nikon", "misc", "private", "xfvc", "canonmsc", "avf_info",
    "nc_flst", "_reports", "contents", "crm", "system volume information",
    "lost.dir",
})
_EIGHT_DIGIT_DATE_RE = re.compile(r"^\d{8}$")


def _ancestors_within(fp: Path, scan_root=None) -> List[Path]:
    """fp's ancestors, nearest first, stopping BEFORE scan_root (strictly
    inside it). Without a scan_root: every ancestor."""
    if scan_root is None:
        return list(fp.parents)
    root = os.path.normcase(os.path.abspath(str(scan_root)))
    out = []
    for parent in fp.parents:
        here = os.path.normcase(os.path.abspath(str(parent)))
        if here == root or not here.startswith(root.rstrip(os.sep) + os.sep):
            break
        out.append(parent)
    return out


def _is_card_root_with_only_companions(folder: Path) -> bool:
    """folder holds only camera-card companions of its DCIM/: the known card
    folders, hidden entries, *_Reports folders and non-media files (a
    firmware .bin or a big sidecar never disqualifies a real card root)."""
    media_exts = set(VIDEO_EXTENSIONS) | set(PHOTO_EXTENSIONS) | AUDIO_EXTENSIONS
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return False
    for e in entries:
        name = e.name
        if name.startswith("."):
            continue
        low = name.casefold()
        try:
            is_dir = e.is_dir(follow_symlinks=False)
        except OSError:
            return False
        if is_dir:
            if low in _DCIM_CARD_ROOT_COMPANIONS or low.endswith("_reports"):
                continue
            return False
        if os.path.splitext(low)[1] in media_exts:
            return False
    return True


def _is_organized_video_container(folder: Path) -> bool:
    """folder is a level of an already-organized tree, never a card root:
    `Videos/<camera>` itself, or `Videos/<camera>/<YYYYMMDD>`. Climbing into
    it would plan a self-nested move on a re-run."""
    if folder.parent.name.casefold() == "videos":
        return True
    return bool(_EIGHT_DIGIT_DATE_RE.match(folder.name)) and \
        folder.parent.parent.name.casefold() == "videos"


def _anchored_card_root(marker: Path, ancestors: List[Path]) -> str:
    """Card folder for a clip inside `marker` (a DCIM/ or XFVC/ folder): the
    folder holding it when that folder is strictly inside the scan, holds
    only card companions and isn't an organized Videos/ level; else the
    marker folder itself."""
    card_root = marker.parent
    if (card_root in ancestors
            and not _is_organized_video_container(card_root)
            and _is_card_root_with_only_companions(card_root)):
        return str(card_root)
    return str(marker)


def _dcim_card_folder(fp: Path, scan_root=None) -> Optional[str]:
    """Card folder for a clip INSIDE a DCIM/ tree: the folder holding DCIM/
    when it is strictly inside scan_root and holds only card companions,
    else DCIM/ itself. None when the clip isn't inside a DCIM/ (a sibling
    DCIM/ folder never anchors anything)."""
    ancestors = _ancestors_within(fp, scan_root)
    dcim = next((p for p in ancestors if p.name.upper() == "DCIM"), None)
    if dcim is None:
        return None
    return _anchored_card_root(dcim, ancestors)


def _find_card_folder(file_path: str, cam_type: str, scan_root=None) -> str:
    """
    Determine the card folder for a classified media file.
    This is used for output routing (creating _Proxy sibling folders).

    For Canon MXF: the folder containing CONTENTS/ (e.g., CanonA001/)
    For Canon CRM: the folder containing CONTENTS/ or CRM/
    For Sony: the folder containing M4ROOT/ or PRIVATE/
    For ARRI: the grandparent of the clip (card root)
    For RED/Blackmagic: the parent of the clip
    For Nikon / Canon_MP4 DCIM cards: see _dcim_card_folder (bounded by
    scan_root, which callers pass when they have it).
    """
    fp = Path(file_path)

    if cam_type == "Canon_MXF":
        # Standard layout: {Card}/CONTENTS/CLIPS001/*.MXF
        # Flattened DIT layout: {Card}/CLIPS001/*.MXF (CONTENTS stripped)
        clips_parent = None
        for parent in fp.parents:
            if (parent / "CONTENTS").exists():
                return str(parent)
            if clips_parent is None and re.match(r'^CLIPS\d+$', parent.name, re.IGNORECASE):
                clips_parent = str(parent.parent)
        if clips_parent:
            return clips_parent
        return str(fp.parent)

    if cam_type == "Canon_CRM":
        reel_candidate = None
        for parent in fp.parents:
            if (parent / "CONTENTS").exists():
                return str(parent)
            if parent.name == "CRM":
                return str(parent.parent)
            # CRM files in REEL_XXX without CRM/ wrapper — save as
            # candidate but keep looking for CRM/ (which takes priority)
            if reel_candidate is None and re.match(r'^REEL_\d+$', parent.name, re.IGNORECASE):
                reel_candidate = str(parent.parent)
        if reel_candidate:
            return reel_candidate
        return str(fp.parent)

    if cam_type == "Panasonic":
        # P2 card: {Card}/CONTENTS/VIDEO/*.MXF beside CONTENTS/{AUDIO,CLIP,
        # ICON,PROXY,VOICE}. The card is the folder holding CONTENTS/, so the
        # whole card (audio essence, clip XML, icons, proxies) moves as one
        # folder and proxies land beside the card, never inside CONTENTS/.
        p2_root = _p2_card_root(fp)
        if p2_root is not None:
            return str(p2_root)
        return str(fp.parent)

    if cam_type == "Canon_MP4":
        # Card root holds DCIM/ (stills-style layout) and/or XFVC/ (R5 Mark II
        # / R1 XF-AVC video reels). Only the DCIM/ or XFVC/ the clip is
        # actually INSIDE anchors the card, never a sibling one.
        dcim_card = _dcim_card_folder(fp, scan_root)
        if dcim_card is not None:
            return dcim_card
        ancestors = _ancestors_within(fp, scan_root)
        for parent in ancestors:
            if parent.name.upper() == "XFVC":
                return _anchored_card_root(parent, ancestors)
        return str(fp.parent)

    if cam_type == "Nikon":
        # Nikon Z bodies write .MOV/.NEV into DCIM/1xxNZ…/ beside the NEF/JPG
        # stills and a NIKON/ folder: the card root (the folder holding DCIM/)
        # is the card, so stills, video and the card's _Reports move as one —
        # but only when that root really is just a card (see
        # _dcim_card_folder); a loose clip's card is its own folder.
        dcim_card = _dcim_card_folder(fp, scan_root)
        if dcim_card is not None:
            return dcim_card
        return str(fp.parent)

    if cam_type == "Sony":
        # Check explicit M4ROOT/XDROOT wrappers FIRST across all ancestors so
        # `B001/XDROOT/Clip/*.MXF` anchors at `B001` (not `B001/XDROOT`).
        clip_parent = None
        for parent in fp.parents:
            if (parent / "M4ROOT").exists():
                return str(parent)
            if parent.name in ("M4ROOT", "XDROOT"):
                return str(parent.parent)
            if clip_parent is None and parent.name.upper() == "CLIP":
                clip_parent = parent.parent
        # Venice/AXSM ({Card}/Clip/{ClipDir}/{clip}.mxf + MEDIAPRO.xml) or
        # stripped M4ROOT/XDROOT leaving a bare CLIP/ or Clip/ folder.
        if clip_parent is not None:
            # AXSM offloads are frequently nested in a same-named card dir
            # (e.g. A001CXAD/A001CXAD/Clip/...) with _Reports beside the outer
            # folder. Anchor at the outer folder so card + reports stay together.
            if clip_parent.parent != clip_parent and clip_parent.parent.name == clip_parent.name:
                return str(clip_parent.parent)
            return str(clip_parent)
        return str(fp.parent)

    if cam_type == "ARRI":
        # ARRI clips are typically in CardID/CardIDXXXXXX/clip.mxf
        # The card folder is 2 levels up from the clip
        if fp.parent.parent != fp.parent:
            return str(fp.parent.parent)
        return str(fp.parent)

    if cam_type == "RED":
        # RED layout: {Card}.RDM/{Clip}.RDC/{Clip}_NNN.R3D
        # The .RDM folder is the card (mag); .RDC is one clip; .R3D files are
        # 4 GB segments of one clip. Prefer the .RDM ancestor as the card folder
        # so all clips in the same mag group together. If the offload was
        # stripped of its .RDM wrapper, fall back to the .RDC's parent.
        rdc_parent = None
        for parent in fp.parents:
            if parent.suffix.upper() == ".RDM":
                return str(parent)
            if parent.suffix.upper() == ".RDC" and rdc_parent is None:
                rdc_parent = str(parent.parent)
        return rdc_parent or str(fp.parent)

    # Blackmagic, Apple (cardless iPhone/iPad folders), etc.: the clip's
    # immediate parent IS the card/source folder.
    return str(fp.parent)


_RED_SEGMENT_PATTERN = re.compile(r'^(.+)_(\d{3})\.r3d$', re.IGNORECASE)


def _collapse_red_segments(classified_files: List[Tuple[str, "CameraDetectionResult"]]
                           ) -> List[Tuple[str, "CameraDetectionResult"]]:
    """
    Collapse RED multi-segment .R3D files into one entry per logical clip.

    RED splits a single shot into ~4 GB segments named {Clip}_001.R3D,
    {Clip}_002.R3D, ... All segments live in one .RDC folder and represent
    one clip. Resolve auto-spans them on import when handed the first segment,
    so we keep only that segment and drop the rest from the scan.

    Grouping strategy:
      1. If parent folder is *.RDC, group by the .RDC path (canonical layout)
      2. Otherwise, group by {parent}/{filename-stem-without-_NNN} so loose
         offloads (no .RDC wrapper) still collapse correctly
      3. Files that don't match the segment pattern at all pass through unchanged
    """
    groups: Dict[str, List[Tuple[str, "CameraDetectionResult"]]] = defaultdict(list)
    passthrough: List[Tuple[str, "CameraDetectionResult"]] = []

    for file_path, detection in classified_files:
        if detection.camera_type != "RED":
            passthrough.append((file_path, detection))
            continue
        fp = Path(file_path)
        if fp.parent.suffix.upper() == ".RDC":
            key = str(fp.parent)
        else:
            m = _RED_SEGMENT_PATTERN.match(fp.name)
            if m:
                key = f"{fp.parent}/{m.group(1)}"
            else:
                # Standalone .R3D with no segment suffix — treat as its own clip
                passthrough.append((file_path, detection))
                continue
        groups[key].append((file_path, detection))

    collapsed = list(passthrough)
    dropped = 0
    for key, segments in groups.items():
        # Sort by filename so _001 wins; that's the segment Resolve expects
        segments.sort(key=lambda s: Path(s[0]).name)
        collapsed.append(segments[0])
        dropped += len(segments) - 1

    if dropped:
        log.info(f"Collapsed {dropped} RED segment file(s) into their parent clips")

    return collapsed


def _unidentified_detection(ext: str) -> CameraDetectionResult:
    """Fallback detection for a video file no camera detector claimed."""
    return CameraDetectionResult(
        camera_type=UNIDENTIFIED_CAMERA_TYPE,
        camera_label=UNIDENTIFIED_LABEL,
        confidence="unresolved",
        evidence=[DetectionEvidence(
            method="extension",
            source=f"{ext} video with no camera evidence",
            confidence="inferred",
            camera_type=UNIDENTIFIED_CAMERA_TYPE,
            camera_label=None,
        )],
        media_kind="video",
    )


def _is_unidentified_card(card: "CardInfo") -> bool:
    """True for a catch-all card (scan-time detection claimed nothing) that
    the user hasn't named yet."""
    return (getattr(card.detection, "camera_type", None) == UNIDENTIFIED_CAMERA_TYPE
            and card.camera_label in (UNIDENTIFIED_LABEL, UNIDENTIFIED_CAMERA_TYPE))


def _apply_probe_metadata(clip: "MediaClip", context: Optional[dict] = None) -> None:
    """Fill a clip's resolution / fps / duration / codec / audio channels from
    its container header (no Resolve), or, for MXF / CRM clips, from the
    camera's XML sidecars (Sony M01 / MEDIAPRO, Canon NewsML; MEDIAPRO parsed
    once per card through `context`). Fields nothing can read stay None;
    preflight's Resolve read may still fill or refine them."""
    moov_cache = context.get("qt_moov_cache") if context is not None else None
    meta = probe_media_metadata(clip.path, moov_cache=moov_cache)
    if meta is None and clip.extension in SIDECAR_PROBE_EXTENSIONS:
        meta = probe_sidecar_metadata(clip.path, context=context)
    if meta is None:
        return
    for attr in ("width", "height", "fps", "duration_sec", "codec", "audio_channels"):
        value = getattr(meta, attr)
        if value is not None:
            setattr(clip, attr, value)


def scan_input_folder(input_path: str) -> List[CardInfo]:
    """
    Scan an input folder for camera media files using evidence-fusion detection.

    Instead of guessing folder structure and working top-down, this does a
    bottom-up approach:
    1. Recursively find ALL video files under the input path
    2. Classify each file using per-brand detector modules (evidence fusion)
    3. Extract card ID from each filename
    4. Group clips into cards by (camera_type, card_id, card_folder)

    This handles any folder layout — deeply nested, flat, or unconventional —
    because classification is based on file properties, not folder naming.
    """
    input_dir = Path(input_path)
    if not input_dir.exists():
        log.error(f"Input path does not exist: {input_path}")
        return []

    # Folders to skip during recursive scan
    SKIP_FOLDER_NAMES = {'Transfer Logs', 'ascmhl', '.Spotlight-V100', '.fseventsd'}

    # Shared context for detector caches (ALE, MIF, Blackmagic MOV, etc.)
    detection_context: dict = {}

    # finding #47: os.walk(onerror=None) silently drops a whole subtree when a
    # directory can't be listed (permission denied, I/O error on a flaky
    # external drive). For an irreplaceable-footage workflow that means media
    # can go un-proxied while the scan reports success. Record every failure so
    # it is SURFACED (as a preflight warning) instead of vanishing — but do NOT
    # abort the whole scan over one bad subtree.
    global _LAST_SCAN_WARNINGS, _LAST_SCAN_IN_CAMERA_PROXIES
    _LAST_SCAN_WARNINGS = []
    _LAST_SCAN_IN_CAMERA_PROXIES = {}

    def _on_walk_error(err: OSError):
        failed_path = getattr(err, "filename", None) or str(err)
        msg = (f"Could not read folder during scan: {failed_path} ({err}). "
               f"Media under it may be MISSING from the proxy set.")
        log.warning(msg)
        _LAST_SCAN_WARNINGS.append(msg)

    # Step 1: Recursively find and classify all media files
    classified_files = []  # list of (file_path, CameraDetectionResult)

    for root, dirs, files in os.walk(input_dir, onerror=_on_walk_error):
        # Skip hidden dirs, proxy dirs, report dirs
        dirs[:] = [d for d in dirs if not d.startswith('.')
                   and not d.endswith('_Proxy')
                   and not d.endswith('_Reports')
                   and d not in SKIP_FOLDER_NAMES]
        if _is_p2_contents_dir(Path(root)):
            # P2 card: AUDIO/*.MXF is audio essence (never an Unidentified
            # video card), CLIP/ICON/VOICE hold no video. PROXY stays in the
            # walk so its files are recorded as skipped in-camera proxies.
            dirs[:] = [d for d in dirs
                       if d.upper() not in P2_COMPANION_DIRS or d.upper() == "PROXY"]
        dirs.sort()

        for filename in files:
            if filename.startswith('.'):
                continue
            ext = Path(filename).suffix.lower()
            if ext not in VIDEO_EXTENSIONS and ext not in IN_CAMERA_PROXY_EXTENSIONS:
                continue

            file_path = os.path.join(root, filename)

            # Camera-written proxies (Canon *_CANON_Proxy.MP4, Sony M4ROOT/SUB,
            # Proxy/ folders) carry the original's make/model, so the detectors
            # would claim them as a second set of originals. Only originals
            # are transcoded — record the skip so the UI can show it.
            proxy_reason = in_camera_proxy_reason(file_path)
            if proxy_reason:
                info = _LAST_SCAN_IN_CAMERA_PROXIES.setdefault(
                    root, {"count": 0, "reason": proxy_reason})
                info["count"] += 1
                continue

            result = _classify_media_file(file_path, detection_context)

            if result is None and ext not in _CATCH_ALL_EXCLUDED_EXTENSIONS:
                # No detector claimed this video. Don't drop it: it can still
                # be proxied. Its card is flagged for review (see
                # _evaluate_card_review), so reorganize never moves it until
                # the user names the camera.
                result = _unidentified_detection(ext)

            if result is not None and result.media_kind == "video":
                classified_files.append((file_path, result))

    if _LAST_SCAN_IN_CAMERA_PROXIES:
        n_proxies = sum(i["count"] for i in _LAST_SCAN_IN_CAMERA_PROXIES.values())
        log.info(f"Skipped {n_proxies} in-camera proxy file(s) in "
                 f"{len(_LAST_SCAN_IN_CAMERA_PROXIES)} folder(s) — only camera "
                 f"originals are transcoded")

    if not classified_files:
        log.info(f"No recognized camera media found in {input_path}")
        return []

    # Collapse RED .R3D segments — multiple _NNN.R3D files per .RDC clip
    # become a single MediaClip (Resolve auto-spans them on import)
    classified_files = _collapse_red_segments(classified_files)

    log.info(f"Found {len(classified_files)} media file(s), classifying...")

    # Step 2: Build clips with card IDs and camera types from detection
    cards_by_id: Dict[str, CardInfo] = {}

    for file_path, detection in classified_files:
        fp = Path(file_path)
        filename = fp.name

        # Use the detection result's camera_label as the type for grouping
        # This already incorporates sidecar model refinement from the detector
        cam_type = detection.camera_label

        # For RED, the on-disk file is the first segment ({Clip}_001.R3D)
        # but Resolve auto-spans all segments and treats them as ONE clip
        # named after the .RDC folder. Display the clip name (without the
        # _NNN segment suffix) so the UI and proxy-stem matching see the
        # same name Resolve will use when rendering.
        if detection.camera_type == "RED" and fp.suffix.lower() == ".r3d":
            seg_match = _RED_SEGMENT_PATTERN.match(filename)
            if seg_match:
                filename = f"{seg_match.group(1)}{fp.suffix}"

        # Extract card ID from filename. A catch-all (unidentified) clip has
        # no trustworthy reel in its name, so all of a folder's unidentified
        # clips form ONE card keyed on the folder (one review item, one
        # assignment, one move).
        # Determine the "card folder" for output routing
        card_folder = _find_card_folder(file_path, detection.camera_type,
                                        scan_root=input_dir)
        p2_root = (_p2_card_root(fp)
                   if detection.camera_type == "Panasonic" else None)

        if detection.camera_type == UNIDENTIFIED_CAMERA_TYPE:
            card_id = None
        else:
            card_id = extract_card_id_from_filename(filename)
        if card_id is None and p2_root is not None:
            # P2 clip names (0001AB.MXF) carry no reel; the card root folder
            # name does ("P2_CARD1", "A001"), never the generic "VIDEO".
            cleaned = re.sub(r'[^A-Za-z0-9]+', '', p2_root.name).upper()
            card_id = (cleaned or p2_root.name.upper())[:32] or None
        if card_id is None and detection.camera_type != UNIDENTIFIED_CAMERA_TYPE:
            # Try Canon card folder pattern (CanonA001, CanonB005, CanonA_0003)
            for parent in fp.parents:
                canon_match = CANON_CARD_PATTERN.match(parent.name)
                if canon_match:
                    card_id = canon_match.group(1).upper().replace('_', '')
                    break
        if (card_id is None and detection.camera_type == "Nikon"
                and Path(card_folder) != fp.parent
                and ((Path(card_folder) / "DCIM").is_dir()
                     or Path(card_folder).name.upper() == "DCIM")):
            # Nikon DCIM card: every DCIM/1xxNZ…/ counter folder belongs to
            # the one card root, so key the card on the root's name (a card
            # with 100NZ8 + 101NZ8 stays ONE card, not two on one folder).
            # A card anchored at DCIM/ itself is named after DCIM's parent.
            named = Path(card_folder)
            if named.name.upper() == "DCIM":
                named = named.parent
            cleaned = re.sub(r'[^A-Za-z0-9]+', '', named.name).upper()
            card_id = (cleaned or named.name.upper())[:32] or None
        if card_id is None and fp.parent.name.upper() in STRUCTURAL_FOLDER_NAMES:
            # The clip sits in a generic camera structure folder (Sony
            # M4ROOT/CLIP, XDROOT/Clip, DCIM, ...): that name is the same on
            # EVERY card, so Card1/M4ROOT/CLIP and Card2/M4ROOT/CLIP must not
            # both become "CLIP" (M4). Name the card after its card folder
            # (walking up past structural names), like Nikon and P2 do.
            card_id = _card_id_from_folder(Path(card_folder), fp.parent)
        if card_id is None:
            # Last resort: derive the card_id from the immediate parent folder
            # name. Do NOT truncate to 4 chars (finding #76) — distinct parents
            # like "CARD_ALPHA" / "CARD_BETA" both collapse to "CARD" under a
            # [:4] cut, conflating two separate cards in the collision logic and
            # timeline naming. Keep the full alphanumeric folder name (uppercased,
            # separators stripped) so distinct parents stay distinct; bound the
            # length only to guard against pathological names.
            cleaned = re.sub(r'[^A-Za-z0-9]+', '', fp.parent.name).upper()
            card_id = (cleaned or fp.parent.name.upper())[:32]

        clip = MediaClip(
            path=file_path,
            filename=filename,
            extension=fp.suffix.lower(),
            card_id=card_id,
            camera_type=cam_type,
            card_folder=card_folder,
            detection=detection,
            detection_confidence=getattr(detection, "confidence", "inferred"),
            detection_candidates=list(getattr(detection, "candidates", []) or []),
            conflict_reason=getattr(detection, "conflict_reason", None),
        )
        if clip.extension in PROBE_EXTENSIONS or clip.extension in SIDECAR_PROBE_EXTENSIONS:
            _apply_probe_metadata(clip, detection_context)

        # Group by (camera_type, card_id, card_folder) to prevent offload collisions
        composite_key = f"{cam_type}_{card_id}_{card_folder}"
        if composite_key in cards_by_id:
            cards_by_id[composite_key].clips.append(clip)
        else:
            cards_by_id[composite_key] = CardInfo(
                card_id=card_id,
                camera_type=detection.camera_type,
                camera_label=cam_type,
                card_folder=card_folder,
                clips=[clip],
                detection=detection,
                scan_root=str(input_dir),
            )

    cards = sorted(cards_by_id.values(), key=lambda c: (c.camera_type, c.card_id))

    # Detect card ID collisions (same camera_type + card_id from different folders)
    _detect_card_collisions(cards)

    # Evaluate the needs-review safety gate for every card (Phase 0 —
    # findings #1 #15 #16 #17 #23 #31). Cards that are not confidently named
    # are flagged so the reorg planner refuses to auto-route them.
    for card in cards:
        _evaluate_card_review(card)
        snapshot_card_identity(card)

    # Assign card/offload-scoped proxy folders BEFORE detecting existing
    # proxies, so two distinct cards never share one _Proxy folder (#24 #46 #49).
    _assign_proxy_dirs(cards)

    # Check for already-proxied clips by scanning _Proxy folders
    _detect_existing_proxies(cards, input_dir)

    total_clips = sum(c.clip_count for c in cards)
    proxied_cards = sum(1 for c in cards if c.already_proxied)
    log.info(f"Found {len(cards)} cards with {total_clips} total clips"
             f" ({proxied_cards} already proxied)")
    return cards


def _detect_card_collisions(cards: List[CardInfo]):
    """Detect when multiple cards share the same (camera_type, card_id) — separate offloads."""
    id_groups: Dict[Tuple[str, str], List[CardInfo]] = defaultdict(list)
    for card in cards:
        id_groups[(card.camera_type, card.card_id)].append(card)

    for (cam, cid), group in id_groups.items():
        if len(group) > 1:
            for i, card in enumerate(group):
                card.offload_index = i + 1
                card.collision_warning = (
                    f"Multiple '{cid}' cards found for {cam}. "
                    f"These appear to be separate offloads."
                )


# Confidence levels the engine is willing to auto-route on. Anything weaker
# (or "conflicting") forces the card to user review.
_CONFIDENT_LEVELS = frozenset({"definitive", "strong"})


def _evaluate_card_review(card: CardInfo) -> None:
    """Decide whether a card is safe to auto-route, or must be flagged for
    user review before any media is moved (Phase 0 — findings #1 #15 #16
    #17 #23 #31).

    A card needs_review when ANY of:
      a) detection confidence is "conflicting" or weaker than strong/definitive;
      b) its camera_label is a bare generic ecosystem token (we cannot name a
         model folder safely);
      c) its clips disagree on refined model (post-preflight camera_type
         differs across clips).

    Sets needs_review / review_reason / suggested_label / candidates. Always
    sets suggested_label (so the UI can default a value) and candidates (the
    detection candidates, plus distinct clip models in the mixed-model case).
    """
    # Default best label / candidates.
    card.suggested_label = card.camera_label or card.camera_type or "Unknown"
    if not card.candidates:
        card.candidates = list(getattr(card.detection, "candidates", []) or [])

    reasons = []

    # Catch-all video no detector claimed: one clear reason, always reviewed.
    if _is_unidentified_card(card):
        card.needs_review = True
        card.review_reason = UNIDENTIFIED_REVIEW_REASON
        return

    # (a) confidence gate
    confidence = (
        getattr(card.detection, "confidence", None)
        or (card.clips[0].detection_confidence if card.clips else "inferred")
        or "inferred"
    )
    if confidence == "conflicting":
        cand_str = "/".join(
            cl for _ct, cl in card.candidates
        ) if card.candidates else (card.camera_label or card.camera_type)
        reasons.append(f"conflicting:{cand_str}")
    elif confidence not in _CONFIDENT_LEVELS:
        reasons.append(f"low-confidence:{confidence}")

    # (b) generic-ecosystem-only label
    label = card.camera_label or card.camera_type
    if not label or label in GENERIC_ECOSYSTEM_LABELS:
        reasons.append(f"generic:{label or 'Unknown'}")
    elif len((label or "").strip()) < 2:
        # Backstop: a single character (e.g. a Resolve "Camera #" unit letter
        # "A"/"B") is never a real camera model and must never become a
        # destination folder name (finding #16). Detector-side guards (Phase 1)
        # reject these at the source; this is the last line of defense.
        reasons.append(f"invalid-label:{(label or '').strip()}")

    # (c) clips disagree on refined model (matters after preflight refinement,
    # but also catches a mixed scan-time grouping). Compare the per-clip
    # camera_type labels; ignore empties.
    clip_models = []
    for c in card.clips:
        m = (c.camera_type or "").strip()
        if m:
            clip_models.append(m)
    distinct_models = sorted(set(clip_models))
    if len(distinct_models) > 1:
        reasons.append("mixed-model:" + "/".join(distinct_models))
        # Surface the distinct clip models as candidates for the UI.
        existing = {cl for _ct, cl in card.candidates}
        for m in distinct_models:
            if m not in existing:
                card.candidates.append((card.camera_type, m))

    if reasons:
        card.needs_review = True
        card.review_reason = "; ".join(reasons)
    else:
        card.needs_review = False
        card.review_reason = ""


# ============================================================================
# USER CAMERA ASSIGNMENTS (Phase 5 — finding #51, consumes Phase 0.3 review gate)
# ============================================================================
#
# When the engine refuses to auto-route a card (needs_review) or blocks a card
# for an identity collision, the UI lets the user pick a camera/model for that
# card so it can be safely moved. Those choices arrive as "assignments": a list
# (or map) keyed by the card's SOURCE FOLDER PATH — the same value surfaced in
# needs_review/blocked items as "source". The source path is used as the key
# (NOT card_id) because card_id can collide across separate offloads, whereas
# the on-disk card folder is unique.
#
# Assignment shape (per card), both list-of-dicts and dict-keyed-by-source
# accepted:
#   {"source": "/abs/path/to/CardFolder",  # stable key (== card.card_folder)
#    "camera_label": "C400",               # user-chosen model/label (untrusted)
#    "confirm": false}                     # confirm a blocked/collision card
#
# Behavior for an assigned card (apply_card_assignments):
#   - camera_label/camera_type ← sanitize_label(user_label, fallback=ecosystem).
#     The raw UI string is NEVER trusted as a path; it always goes through
#     sanitize_label (findings #6 #7 #16 #60).
#   - needs_review is cleared for that card (the user has resolved the
#     uncertainty) UNLESS the card's review reason is a NON-identity safety
#     block (e.g. unclassified-media) and the user did not pass confirm=True.
#   - The card is re-evaluated only for the gates an assignment cannot resolve;
#     a confident user label clears the generic/low-confidence/mixed gates.
#
# Idempotent: applying the same assignments twice yields the same result.
# Collision re-checks (offload-identity, duplicate-destination) are re-run by
# build_reorganize_plan AFTER assignments are applied, so an assignment that
# creates a NEW collision still ends up blocked and surfaced.


def _normalize_assignments(assignments) -> Dict[str, dict]:
    """Normalize the assignments param into {source_path: assignment_dict}.

    Accepts either:
      - a list of dicts, each carrying its own "source" key, or
      - a dict already keyed by source path → assignment dict.

    Source paths are normalized with os.path.normpath so a trailing slash or
    "./" cannot cause a key miss against card.card_folder. Returns {} for any
    falsy / malformed input (assignments are always optional).
    """
    out: Dict[str, dict] = {}
    if not assignments:
        return out
    if isinstance(assignments, dict):
        items = []
        for src, val in assignments.items():
            if isinstance(val, dict):
                entry = dict(val)
                entry.setdefault("source", src)
            else:
                # Bare value → treat as the camera label.
                entry = {"source": src, "camera_label": val}
            items.append(entry)
    else:
        items = [a for a in assignments if isinstance(a, dict)]

    for a in items:
        src = a.get("source") or a.get("card_folder") or a.get("path")
        if not src:
            continue
        out[os.path.normpath(str(src))] = a
    return out


def parse_date_override(value) -> str:
    """Validate a user-supplied shoot date ("YYYYMMDD", "YYYY-MM-DD" or
    "YYYY_MM_DD") and return it as "YYYYMMDD". Raises ValueError with a
    readable message for anything that isn't a real date in the accepted
    range (same rules as dates read from clips and folders)."""
    text = str(value).strip()
    m = re.fullmatch(r'(\d{4})[-_]?(\d{2})[-_]?(\d{2})', text)
    if not m:
        raise ValueError(f"Date override {text!r} is not YYYYMMDD or YYYY-MM-DD")
    parsed = _parse_valid_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    if not parsed:
        raise ValueError(f"Date override {text!r} is not a valid shoot date")
    return parsed


_IDENTITY_FIELDS = ("camera_type", "camera_label", "detection", "needs_review",
                    "review_reason", "suggested_label")


def snapshot_card_identity(card: CardInfo) -> None:
    """Record the card's current (detected, unassigned) identity as the one
    apply_card_assignments restores. Called after scan's review gate and
    after preflight refines labels from Resolve."""
    snap = {f: getattr(card, f) for f in _IDENTITY_FIELDS}
    snap["candidates"] = list(card.candidates or [])
    card._orig_identity = snap


def restore_card_identity(card: CardInfo) -> None:
    """Undo every user assignment on a card: its detected identity comes back
    (snapshotting it first if none was taken yet) and the date override /
    confirmation are cleared."""
    snap = card._orig_identity
    if snap is None:
        snapshot_card_identity(card)
    else:
        for f in _IDENTITY_FIELDS:
            setattr(card, f, snap[f])
        card.candidates = list(snap["candidates"])
    card.date_override = None
    card.date_override_error = None
    card.assignment_confirmed = False


def apply_card_assignments(cards: List[CardInfo], assignments) -> None:
    """Apply user camera assignments to scanned cards, in place and idempotently.

    For each card whose source folder matches an assignment:
      - sanitize the user label and adopt it as the card's camera_label /
        camera_type (so it routes to Videos/{sanitized}/...); the raw string is
        NEVER used directly as a path component (findings #6 #7 #16 #60).
      - clear needs_review, since the user has explicitly resolved which camera
        this card is. The card may still be BLOCKED later by build_reorganize_plan
        if applying the assignment created (or left) a destination/identity
        collision — that re-check runs after this.

    A card that is blocked for a NON-identity safety reason (unclassified-media /
    contains-video, surfaced as a blocked item, not a needs_review item) is NOT
    routed by an assignment alone — those are file-content hazards a label cannot
    fix. They only proceed when the assignment carries confirm=True (explicit
    user override). We mark such confirmed cards via `assignment_confirmed` so
    the planner's safety nets know the user accepted the risk.

    Every call starts from the cards' detected identity (restore_card_identity)
    and applies ONLY the assignments passed now, so a label or date the user
    withdrew is really gone: the card is back in review / on its own date.
    """
    for card in cards:
        restore_card_identity(card)
    norm = _normalize_assignments(assignments)
    if not norm:
        return

    for card in cards:
        key = os.path.normpath(str(card.card_folder))
        a = norm.get(key)
        if not a:
            continue

        raw_label = a.get("camera_label") or a.get("label") or a.get("camera_type")
        if raw_label:
            fallback = sanitize_label(card.camera_type, "Unknown")
            clean = sanitize_label(raw_label, fallback=fallback)
            card.camera_label = clean
            card.camera_type = clean

        # Optional shoot-date override (works on ANY card, confident or not).
        raw_date = a.get("date")
        if raw_date not in (None, ""):
            try:
                card.date_override = parse_date_override(raw_date)
            except ValueError as e:
                card.date_override_error = str(e)

        # A date-only entry doesn't say which camera this is, so it can't
        # resolve a review flag. A label (or an explicit confirm) does.
        if not raw_label and "confirm" not in a:
            continue

        # The user has chosen this card's camera — clear the review gate so the
        # planner emits an executable move. Idempotent.
        card.needs_review = False
        card.review_reason = ""
        card.suggested_label = card.camera_label or card.camera_type
        # Record explicit confirmation of a content-hazard block (so the
        # unclassified-media / collision nets can honor an override).
        card.assignment_confirmed = bool(a.get("confirm", False))


# A proxy file smaller than this is treated as not-a-real-proxy (zero-byte
# stub, truncated/aborted render, placeholder). A real H.264 proxy of even a
# few frames is comfortably larger than 8 KB. Used by the status sanity check
# (findings #48 #77) so a coincidental or corrupt file never marks a card
# "complete" and silently skips its footage.
_MIN_PROXY_BYTES = 8 * 1024

# Camera clocks are routinely hours off the machine clock (unset timezone, DST,
# home-timezone cameras, exFAT local-time semantics), so a source clip's mtime
# can LEAD the wall-clock time its proxy was rendered at. 26h covers the worst
# real-world timezone spread (UTC-12 .. UTC+14) plus drift — the same bound
# rsync-style tools use for FAT timestamps. A proxy predating its source by
# MORE than this is genuinely stale (yesterday's stray, a re-offloaded reshoot);
# within it, the mtimes are treated as same-render-session clock skew.
_PROXY_MTIME_SKEW_TOLERANCE_SEC = 26 * 3600


def _acceptable_proxy_stems(clip: MediaClip,
                            profile: Optional[OutputProfile] = None) -> set:
    """Return the set of proxy filename stems that legitimately satisfy this
    clip.

    With a `profile` that adds a file name prefix/suffix, the profile's names
    (`expected_proxy_stem`, e.g. `A001C003_Proxy`) are accepted as well. The
    plain source stems always count, so a card proxied before the naming
    changed (or by another profile) is still recognized as proxied.

    Normally that is just the clip's display-name stem. For RED, scan strips the
    `_NNN` segment suffix from `clip.filename` (canonical .RDC layout names the
    spanned clip after the .RDC folder), but a LOOSE RED offload with no .RDC
    wrapper makes Resolve name the proxy after the on-disk first segment
    (`..._001.mov`). So also accept the original first-segment stem from
    `clip.path` (finding #77) — otherwise good RED proxies are never detected
    and the card is needlessly re-rendered every run.
    """
    stems = {Path(clip.filename).stem}
    if profile is not None and profile.is_emotion_studios:
        return stems
    try:
        stems.add(Path(clip.path).stem)
    except Exception:
        pass
    if profile is not None and profile.renames_output:
        stems |= {expected_proxy_stem(profile, s) for s in list(stems)}
    return stems


def _clip_mtime(clip: MediaClip) -> Optional[float]:
    """Modification time of the clip's source file, or None if unavailable."""
    try:
        return os.path.getmtime(clip.path)
    except OSError:
        return None


def _proxy_problem(path: Path, clip: MediaClip, size: Optional[int] = None,
                   mtime: Optional[float] = None, check_mtime: bool = True,
                   profile: Optional[OutputProfile] = None) -> Optional[str]:
    """Why this proxy file can't stand in for `clip`, or None if it can.

    In order: non-trivial size (#48 #77), not genuinely older than its source
    (HOLE 5, with camera clock skew tolerance), a finished container
    (proxy_verify: QuickTime moov/mdat/video track, MXF footer), and, when the
    source length is known (after preflight), the same length and, when
    both rates are known, the same frame rate (24 never passes for 23.976).
    Problems read
    after the file name: "A001C003.mov is cut short: ..."."""
    try:
        if size is None or mtime is None:
            st = path.stat()
            size, mtime = st.st_size, st.st_mtime
    except OSError as e:
        return f"couldn't be read ({e.strerror or e})"
    if size < _MIN_PROXY_BYTES:
        return f"is only {size:,} bytes"
    if check_mtime:
        # Provenance: a real proxy is rendered after the source exists, so its
        # mtime must be >= the source's, modulo camera clock skew
        # (_PROXY_MTIME_SKEW_TOLERANCE_SEC). A source mtime in the FUTURE is
        # provably from an unreliable clock, so the comparison is skipped. If
        # the source mtime can't be read, the other checks still apply.
        src_mtime = _clip_mtime(clip)
        if (src_mtime is not None
                and src_mtime - mtime > _PROXY_MTIME_SKEW_TOLERANCE_SEC
                and src_mtime <= time.time()):
            return "is older than its source clip"
    probe = probe_proxy(path)
    if not probe.complete:
        return probe.problem or "isn't a finished proxy"
    if not duration_matches(probe.duration_sec, clip.duration_sec, clip.fps):
        return (f"is {probe.duration_sec:.1f} s long but the source is "
                f"{clip.duration_sec:.1f} s")
    if not fps_matches(probe.fps, clip.fps):
        return f"is {probe.fps:g} fps but the source is {clip.fps:g} fps"
    if profile is not None and profile.is_emotion_studios:
        if path.suffix.lower() != ".mov" or probe.video_fourcc not in (b"hvc1", b"hev1"):
            return "isn't a QuickTime H.265 proxy"
        if not (clip.width and clip.height and probe.raster):
            return "couldn't be verified against the source frame size"
        if clip.audio_channels is None or probe.audio_channels is None:
            return "couldn't be verified against the source audio channels"
        if probe.audio_channels != clip.audio_channels:
            return (f"has {probe.audio_channels} audio channels, but the source has "
                    f"{clip.audio_channels}")
        expected = (clip.width, clip.height)
        if probe.raster != expected:
            return (f"is {probe.raster[0]}×{probe.raster[1]}, but the source is "
                    f"{expected[0]}×{expected[1]}")
    if profile is not None and profile.resolution != "source" and probe.raster:
        expected = output_dimensions(profile, clip.width, clip.height)
        if all(expected) and probe.raster != expected:
            actual_w, actual_h = probe.raster
            expected_w, expected_h = expected
            return (f"is {actual_w}×{actual_h}, but the profile calls for "
                    f"{expected_w}×{expected_h}")
    return None


PROXY_CONFLICT_MESSAGE = (
    "Existing finished proxy belongs to a different clip — won't overwrite "
    "automatically; enable Re-render or pick a fresh folder")


def _is_finished_proxy_file(path: Path, size: Optional[int] = None) -> bool:
    """True when `path` is a big-enough, FINISHED proxy container, whatever
    clip it belongs to (probe results are cached)."""
    try:
        if size is None:
            size = path.stat().st_size
        if size < _MIN_PROXY_BYTES:
            return False
        return bool(probe_proxy(path).complete)
    except OSError:
        return False


def clip_will_render(clip: MediaClip, force_rerender: bool = False) -> bool:
    """Whether a render of this clip's card renders this clip: everything
    with force_rerender (staged, verified, then swapped in), otherwise clips
    without a usable proxy, except custom-root conflicts (H3), which Resolve
    would render straight over another clip's finished proxy."""
    if force_rerender:
        return True
    return clip.proxy_state != "ok" and not getattr(clip, "proxy_conflict", False)


def _proxy_files_by_stem(proxy_folder: Path) -> Dict[str, List[Tuple[Path, int, float]]]:
    """stem -> [(path, size, mtime)] for every proxy-type file in a folder.
    A stem can have several files (e.g. .mov from one profile, .mxf from
    another); a clip is covered if any of them is usable."""
    out: Dict[str, List[Tuple[Path, int, float]]] = defaultdict(list)
    try:
        entries = list(proxy_folder.iterdir())
    except OSError:
        return out
    for f in entries:
        try:
            if not f.is_file() or f.suffix.lower() not in PROXY_OUTPUT_EXTENSIONS:
                continue
            st = f.stat()
            out[f.stem].append((f, st.st_size, st.st_mtime))
        except OSError:
            out[f.stem].append((f, 0, 0.0))
    return out


def _detect_existing_proxies(cards: List[CardInfo], scan_dir: Path,
                             output_mode: str = "sibling",
                             output_base: str = "",
                             profile: Optional[OutputProfile] = None,
                             scan_root: Optional[str] = None):
    """
    Card-scoped, per-clip proxy detection for the ACTUAL chosen
    output_mode/output_base.

    Every clip gets `proxy_state`: "ok" (a usable proxy), "bad" (a same-name
    file that isn't usable: see `_proxy_problem`, reason in `proxy_problem`)
    or "missing". Each card gets:
    - "complete": every clip is ok → nothing to render for this card
    - "partial": some clips have a proxy file (usable or not) → only the clips
      that aren't ok are rendered; bad files are replaced at render start
    - "none": no proxies found
    plus `proxied_count` (ok clips) and `proxy_bad_count`.

    The folder is `derive_proxy_dir(card, output_mode, output_base)`, the SAME
    helper render and cleanup use with the same mode inputs, so they can never
    disagree on the directory (findings #49, HOLE 4), and it's card/offload
    scoped so two distinct cards never share one proxy folder (#24 #46).

    Usable means more than a filename coincidence (#48 #77 + HOLE 5): a
    non-trivial size, not older than the source beyond camera clock skew, a
    finished container (a crashed or stopped render leaves a same-name file
    that is big enough but has no QuickTime index / MXF footer), and, once
    preflight has read the source length from Resolve, the same length.
    Detection only reads; nothing is deleted here.

    `profile` (optional) adds that profile's prefixed/suffixed proxy names to
    the names a clip's proxy may have (`_acceptable_proxy_stems`).
    """
    for card in cards:
        card.proxy_status = "none"
        card.proxied_count = 0
        card.proxy_bad_count = 0
        card.already_proxied = False
        card.proxy_folder = None
        card.proxy_conflict_count = 0
        for clip in card.clips:
            clip.proxy_state = "missing"
            clip.proxy_problem = None
            clip.proxy_conflict = False

        # Canonical, card-scoped proxy folder for the chosen mode. This is the
        # exact location render writes to and the only folder cleanup is ever
        # allowed to touch — never a shared label-only folder. Populate it even
        # when the folder doesn't exist yet so Preflight can show the user
        # exactly where proxies will land before rendering.
        proxy_folder = Path(derive_proxy_dir(card, output_mode, output_base, scan_root))
        card.proxy_folder = str(proxy_folder)
        if not proxy_folder.exists():
            continue
        proxy_files = _proxy_files_by_stem(proxy_folder)
        if not proxy_files:
            continue

        for clip in card.clips:
            candidates = [entry for s in sorted(_acceptable_proxy_stems(clip, profile))
                          for entry in proxy_files.get(s, [])]
            if not candidates:
                continue
            problem = None
            for path, size, mtime in candidates:
                problem = _proxy_problem(path, clip, size, mtime, profile=profile)
                if problem is None:
                    clip.proxy_state = "ok"
                    break
            if clip.proxy_state != "ok":
                clip.proxy_state = "bad"
                clip.proxy_problem = f"{candidates[0][0].name} {problem}"
                # A shared custom root can hold an EARLIER shoot's finished
                # proxies with the same clip names (C0001.mov). A finished
                # container that fails only length / fps / age is most likely
                # that other clip's proxy: never delete or overwrite it (H3).
                # ANY finished candidate counts: a broken leftover beside it
                # must not unlock deleting the other shoot's proxy.
                if output_mode == "custom_root" and any(
                        _is_finished_proxy_file(path, size)
                        for path, size, _mtime in candidates):
                    clip.proxy_conflict = True
                    clip.proxy_problem = (
                        f"{candidates[0][0].name} {problem}. "
                        f"{PROXY_CONFLICT_MESSAGE}")

        usable = sum(1 for c in card.clips if c.proxy_state == "ok")
        bad = sum(1 for c in card.clips if c.proxy_state == "bad")
        card.proxied_count = usable
        card.proxy_bad_count = bad
        card.proxy_conflict_count = sum(1 for c in card.clips if c.proxy_conflict)
        card.proxy_folder = str(proxy_folder)

        if usable >= card.clip_count and card.clip_count > 0:
            card.proxy_status = "complete"
            card.already_proxied = True
            log.debug(f"Card {card.card_id} ({card.camera_label}): fully proxied "
                      f"({usable}/{card.clip_count} in {proxy_folder.name})")
        elif usable or bad:
            card.proxy_status = "partial"
            log.debug(f"Card {card.card_id} ({card.camera_label}): partially proxied "
                      f"({usable} usable, {bad} unusable, {card.clip_count} clips "
                      f"in {proxy_folder.name})")


def _cleanup_proxy_dir(proxy_dir: Path, clips: List[MediaClip],
                       profile: Optional[OutputProfile] = None) -> int:
    """Delete only the proxy files in `proxy_dir` whose stem matches one of
    `clips` (display-name or RED first-segment stem). Returns count deleted.

    This is the shared, strictly clip-scoped deletion primitive used by both
    preflight cleanup and render-time partial cleanup, so neither can ever
    delete a file that does not belong to these clips (finding #24)."""
    if not proxy_dir.exists():
        return 0
    clip_stems: set = set()
    for c in clips:
        clip_stems |= _acceptable_proxy_stems(c, profile)
    deleted = 0
    for f in proxy_dir.iterdir():
        if f.is_file() and f.stem in clip_stems and f.suffix.lower() in PROXY_OUTPUT_EXTENSIONS:
            try:
                f.unlink()
                deleted += 1
            except OSError as e:
                log.warning(f"Failed to delete partial proxy {f}: {e}")
    return deleted


def remove_unusable_proxies(card: CardInfo,
                            profile: Optional[OutputProfile] = None) -> int:
    """Delete this card's UNUSABLE proxies (clips in state "bad": unfinished,
    wrong length, too small or stale) so the render can replace them. Usable
    proxies are kept; only the missing/bad clips get rendered.

    Called at render start (prepare_render), never at preflight: checking
    must not change files. Scoped like cleanup_partial_proxies: only this
    card's own proxy folder, only stems of this card's bad clips (including
    the `profile`'s prefixed/suffixed names, when it has them)."""
    if not card.proxy_folder:
        return 0
    # Custom-root conflicts (H3) are another clip's finished proxy: kept.
    bad = [c for c in card.clips
           if c.proxy_state == "bad" and not getattr(c, "proxy_conflict", False)]
    if not bad:
        return 0
    deleted = _cleanup_proxy_dir(Path(card.proxy_folder), bad, profile)
    if deleted:
        log.info(f"Removed {deleted} unusable proxies for {card.card_id} "
                 f"({card.camera_label}) before re-rendering them")
    return deleted


def cleanup_partial_proxies(card: CardInfo, profile: Optional[OutputProfile] = None):
    """
    Delete partial proxy files for a partially-proxied card before re-rendering.

    Card-scoped on two axes so it can NEVER delete another card's proxies
    (finding #24):
      1. it only ever looks inside `card.proxy_folder`, which is set by
         `_detect_existing_proxies` to this card's own card/offload-scoped
         `_Proxy` folder (`derive_proxy_dir`) — distinct cards have distinct
         folders, so cleanup of card B cannot reach card A's directory; and
      2. within that folder it only unlinks files whose stem matches one of
         THIS card's clips (display-name or RED first-segment stem).
    """
    if not card.proxy_folder or card.proxy_status != "partial":
        return 0

    deleted = _cleanup_proxy_dir(Path(card.proxy_folder), card.clips, profile)

    if deleted:
        log.info(f"Cleaned {deleted} partial proxies for {card.card_id} ({card.camera_label})")
        card.proxy_status = "none"
        card.proxied_count = 0
        card.already_proxied = False

    return deleted


# ============================================================================
# FOOTAGE REORGANIZATION
# ============================================================================

# Common drive name suffixes to strip when inferring job name
_DRIVE_NAME_SUFFIXES = re.compile(
    r'\s*[-_ ]*(backup|master|copy|archive|working|bak|dupe|clone)\s*$',
    re.IGNORECASE,
)

# Job name pattern: 2-5 letter client abbreviation, separator, 4-digit number,
# separator, short description. e.g. "ado_5950_spot-int", "emo-2317-example"
# Allows multiple separators (DITs sometimes add extra spaces like "ado_ 5950")
_JOB_NAME_PATTERN = re.compile(
    r'[a-zA-Z]{2,5}[-_ ]+\d{4}[-_ ]+[a-zA-Z][-a-zA-Z0-9_ ]*'
)

# Reel/roll pattern: A001, B002, C003 etc. at start of folder name
_REEL_PATTERN = re.compile(r'^([A-Z]\d{3,4})', re.IGNORECASE)

# Sound roll pattern: "Sound Roll 001" etc.
_SOUND_ROLL_PATTERN = re.compile(r'^Sound Roll\s+(\d+)', re.IGNORECASE)

# Date patterns found in folder names.
#
# All three are anchored to NON-DIGIT boundaries via (?<!\d) ... (?!\d) so an
# 8-digit (or longer) run buried inside a larger digit string is NEVER read as
# a date (findings #18 #43). e.g. "phone_2025551234" (10-digit run) and
# "x12025060199" (11-digit run) yield no match.
_DATE_UNDERSCORE = re.compile(r'(?<!\d)(\d{4})_(\d{2})_(\d{2})(?!\d)')  # 2026_03_31
_DATE_COMPACT = re.compile(r'(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)')        # 20260331
_DATE_DASHED = re.compile(r'(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)')       # 2025-12-04

# YYMMDD date embedded in cinema camera clip filenames after card+clip ID:
#   A001C001_260203N5_CANON.CRM        → 260203
#   B_0001C001X260203_143122CO_CANON   → 260203
#   C001C001_260203PU.MP4              → 260203
# Current Canon bodies (C400 / C80 / C50) put a one-letter format code before
# the date: X = Cinema RAW Light, A = XF-AVC MXF, H = XFVC MP4. Only X is
# matched, deliberately: on a real C400 B-cam (clock reset to 2024-01-02,
# A_/B_…A240102 names) widening to A/H let the bad camera clock override the
# DIT's dated folder. Those formats date from the ancestor folder, then mtime.
_CLIP_DATE_PATTERN = re.compile(
    r'[A-Z]_?\d{3,4}C\d{3,4}[_X](\d{6})', re.IGNORECASE
)

# Sound Devices recorder patterns in folder names
_SD_RECORDER_PATTERN = re.compile(
    r'\b(833|633|688|664|mixpre[- ]?\d+|scorpio)\b', re.IGNORECASE
)

# Zaxcom recorder patterns in folder names.
# "maxx" requires "zaxcom" prefix to avoid false positives in job names.
# The trailing \s* was dropped (finding #10): it swallowed the trailing space
# (e.g. "Nova "), and word-boundary matching makes it unnecessary.
_ZAXCOM_RECORDER_PATTERN = re.compile(
    r'\b(nova\d*|nomad\d*|deva\d*|zaxcom\s*maxx)\b', re.IGNORECASE
)
# Looser pattern for use inside Zaxcom CSV reports (already confirmed Zaxcom)
_ZAXCOM_CSV_PATTERN = re.compile(
    r'\b(nova\s*\d*|nomad\s*\d*|deva\s*\d*|maxx)\b', re.IGNORECASE
)

# Tentacle TrackE pattern
_TRACKE_PATTERN = re.compile(r'\b(track\s*e)\b', re.IGNORECASE)

# Audio extensions
AUDIO_EXTENSIONS = {'.wav', '.bwf', '.aif', '.aiff', '.mp3'}


# ============================================================================
# REORG WALK-UP PURITY (Phase 3 — findings #11 #12 #14 #15 #41)
# ============================================================================
#
# Moving original camera media is irreversible-by-mistake, so before the audio
# or photo passes adopt a folder as a "card root" and os.rename the ENTIRE
# subtree, we verify the subtree contains ONLY the media kind we think it holds
# (plus sidecar/metadata). A stray scratch .wav next to an undetected video clip
# must NEVER drag the video's folder into Audio/, and unrelated sibling folders
# (notes/, deliverables/) must never ride into Photos/.
#
# Sidecar / metadata extensions that are harmless to carry along with either
# audio OR photo media. These describe the media; they are not media themselves.
SIDECAR_EXTENSIONS = frozenset({
    '.txt', '.csv', '.json', '.xml', '.xmp', '.pdf', '.md', '.log',
    '.mhl', '.ale', '.edl', '.html', '.htm', '.rtf', '.ini', '.plist',
    '.cfg', '.lut', '.cube', '.srt', '.thm', '.bin', '.cif', '.mif',
    '.cpf',  # Canon clip property file — sits beside every Canon clip/proxy
    '.ds_store',
})

# Extensionless files (READMEs, hidden markers) and these system names are also
# treated as harmless metadata, not media.
_SIDECAR_NAMES = frozenset({'.ds_store', 'icon\r', 'sdinfo.json'})

# A subtree's contents fall into one of these buckets for the purity check.
# "video" and "unknown" are both disqualifying for audio/photo card roots:
#   - "video": a recognized video extension → would be misrouted out of Videos/
#   - "unknown": a media-like extension the detectors did not classify
#                (corrupt clip, new codec) → unclassified-media safety net (#15)
_PURITY_VIDEO = "video"
_PURITY_UNKNOWN = "unknown"


def _file_purity_class(filename: str, allowed_media: frozenset) -> Optional[str]:
    """Classify one filename for the subtree purity check.

    Returns:
      None              → harmless (allowed media OR sidecar/metadata) — OK to move
      _PURITY_VIDEO     → a recognized VIDEO extension (would be misrouted)
      _PURITY_UNKNOWN   → a media-bearing extension not in `allowed_media` and
                          not a known sidecar (unclassified media — finding #15)

    `allowed_media` is the set of extensions that are legitimately part of the
    card kind being validated (AUDIO_EXTENSIONS for an audio card root,
    the photo-allowed set for a photo card root).
    """
    name = filename.lower()
    if name.startswith('.'):
        # Hidden/dotfiles (.DS_Store, ._resourceforks, .hidden markers) are
        # never media — treat as harmless metadata.
        return None
    ext = os.path.splitext(name)[1]
    if not ext:
        # Extensionless files (README, MEDIAPRO marker, etc.) are metadata.
        return None
    if ext in allowed_media:
        return None
    if ext in SIDECAR_EXTENSIONS:
        return None
    if ext in VIDEO_EXTENSIONS or ext in IN_CAMERA_PROXY_EXTENSIONS:
        # In-camera low-res proxies (.LRV/.LRF) are video too: an audio/photo
        # walk-up must never engulf them.
        return _PURITY_VIDEO
    # Any other extension that is itself a media kind we recognize but which
    # does NOT belong in this card root is "foreign media". Audio extensions
    # inside a photo root (and vice-versa) count as unknown/foreign here.
    if ext in AUDIO_EXTENSIONS or ext in PHOTO_EXTENSIONS:
        return _PURITY_UNKNOWN
    # Everything else (.zip, .dmg, .app payloads, unknown/new codecs the
    # detectors do not recognize) is treated as unclassified media so it is
    # surfaced rather than silently swept (finding #15). Pure document/metadata
    # types are already covered by SIDECAR_EXTENSIONS above.
    return _PURITY_UNKNOWN


def _check_subtree_purity(root: str, allowed_media: frozenset) -> Optional[str]:
    """Walk `root` and return the first disqualifying purity class found, or
    None if the WHOLE subtree contains only `allowed_media` + sidecar/metadata.

    Used before adopting a folder as an audio/photo card root so the wholesale
    os.rename of that subtree cannot engulf video or unclassified media
    (findings #11 #12 #15 #41).

    The verdict is EXHAUSTIVE: it descends into EVERY subdir — including hidden
    (dot) and ``*_Proxy`` dirs. A wholesale os.rename moves those subdirs too,
    so video stashed in a sibling ``footage_Proxy/`` (the app's own prior proxy
    output) or a hidden working dir (e.g. ``B001/.scratch/MOV_001.mov``) MUST
    disqualify the move. Pruning them here would judge such a card "pure" and
    sweep the hidden video into Audio/ or Photos/ (HOLE 1).

    Returns _PURITY_VIDEO or _PURITY_UNKNOWN (video takes precedence so the
    caller can give the most specific reason).
    """
    found_unknown = False
    for dirpath, dirs, files in os.walk(root):
        for f in files:
            cls = _file_purity_class(f, allowed_media)
            if cls == _PURITY_VIDEO:
                return _PURITY_VIDEO
            if cls == _PURITY_UNKNOWN:
                found_unknown = True
    return _PURITY_UNKNOWN if found_unknown else None


# Log schema version for the durable transactional reorganize log.
REORG_LOG_VERSION = 2


def _looks_like_job_name(name: str) -> bool:
    """Check if a string matches the common job name pattern (e.g. ado_5950_spot-int)."""
    return bool(_JOB_NAME_PATTERN.fullmatch(name.strip()))


def _extract_job_name_from_string(s: str) -> Optional[str]:
    """Extract a job name pattern from a longer string (e.g. folder name).

    Strips trailing date patterns first (DITs append YYYYMMDD to folder names),
    then normalizes stray whitespace in the result.
    """
    # Strip trailing dates that DITs append to folder names
    cleaned = re.sub(r'[-_ ]*(20\d{6})$', '', s)
    cleaned = re.sub(r'[-_ ]*(\d{4}_\d{2}_\d{2})$', '', cleaned)
    cleaned = cleaned.rstrip('-_ ')

    m = _JOB_NAME_PATTERN.search(cleaned)
    if not m:
        return None

    result = m.group(0).strip()
    # Remove stray whitespace (e.g. "ado_ 5950" → "ado_5950")
    result = re.sub(r'\s+', '', result)
    # Clean trailing separators
    result = result.rstrip('-_')
    return result if result else None


_JOB_NAME_MAX_LEN = 120


def sanitize_job_name(name) -> str:
    """A job name as ONE safe folder name (M6): no path separators, NUL /
    control characters, '..' traversal or leading dots; whitespace collapsed;
    capped at 120 characters. Raises ValueError when nothing usable is left."""
    s = "" if name is None else str(name)
    s = re.sub(r'[\x00-\x1f\x7f]', '', s)
    s = s.replace('/', '').replace('\\', '').replace(':', '')
    while '..' in s:
        s = s.replace('..', '')
    s = re.sub(r'\s+', ' ', s).strip()
    s = s.lstrip('. ').rstrip(' ')
    s = s[:_JOB_NAME_MAX_LEN].rstrip(' ')
    if not s or s in ('.', '..'):
        raise ValueError(f"Job name {name!r} has no usable characters")
    return s


def detect_job_name(input_path: str) -> str:
    """
    Try to infer a job name from the volume name, folder names, or file metadata.

    Strategy:
    1. Check the volume name or top-level folder — if it looks like a job name, use it.
    2. If not, search immediate children and DIT wrapper folder names for a job name pattern.
    3. If still nothing, check Sound Devices CSV sound reports for a "Job" field.
    4. Fall back to the volume/folder name (user can always override during reorg).
    """
    p = Path(input_path).resolve()

    # Determine the top-level name (volume or folder)
    parts = p.parts
    if len(parts) >= 3 and parts[1] == "Volumes":
        top_name = parts[2]
    else:
        top_name = p.name

    # If scanning a subfolder (not the volume root itself), check the
    # folder's own name first.  This handles template-structured drives
    # where the job folder lives on a generically-named volume (e.g.
    # /Volumes/BACKUP/ado_5982_paypal-webinar — "BACKUP" is the volume,
    # but the scanned folder IS the job).
    if len(parts) > 3 and parts[1] == "Volumes":
        folder_name = p.name
        cleaned_folder = _DRIVE_NAME_SUFFIXES.sub('', folder_name).strip()
        if cleaned_folder and _looks_like_job_name(cleaned_folder):
            return cleaned_folder
        extracted = _extract_job_name_from_string(folder_name)
        if extracted:
            return extracted

    cleaned_top = _DRIVE_NAME_SUFFIXES.sub('', top_name).strip()

    # If the top-level name itself looks like a job name, use it directly
    if _looks_like_job_name(cleaned_top):
        return cleaned_top

    # Search folder names for a job name pattern.
    # Typical structures vary in depth:
    #   /Volumes/DriveName/Source/Video/CameraModel/C001_job_date  (4 deep from volume)
    #   /Volumes/DriveName/Video/CameraModel/C001_job_date         (3 deep from volume)
    #   /Volumes/DriveName/C001_job_date                           (1 deep from volume)
    candidates = []

    def _search_dirs(directory: Path):
        try:
            for item in sorted(directory.iterdir()):
                if not item.is_dir() or item.name.startswith('.'):
                    continue
                extracted = _extract_job_name_from_string(item.name)
                if extracted:
                    candidates.append(extracted)
                else:
                    _search_dirs(item)
        except PermissionError:
            pass

    _search_dirs(p)

    # If we found job name candidates, prefer the most complete (longest) one.
    # Multiple sources may have the same job at different verbosity levels
    # (e.g. "ado-5950-spot-int" from audio vs "ado_5950_spotlights-fy26-intuit"
    # from DIT wrapper folders). The longest variant has the most detail.
    if candidates:
        return max(candidates, key=len)

    # Check Sound Devices CSV sound reports for a "Job" field
    try:
        for csv_path in p.rglob('*.CSV'):
            try:
                with open(csv_path, 'r', errors='ignore', newline='') as f:
                    # csv.reader, not split(','): "Job,Acme Spring,,," must
                    # not carry the trailing commas into the name (M6).
                    for row in csv.reader(f):
                        first = row[0].strip() if row else ""
                        if first == 'Job':
                            job_val = next((c.strip() for c in row[1:] if c.strip()), "")
                            if job_val:
                                try:
                                    return sanitize_job_name(job_val)
                                except ValueError:
                                    pass
                        # Stop reading after the header section
                        if not first or first.startswith('Track'):
                            break
            except (OSError, UnicodeDecodeError):
                continue
    except PermissionError:
        pass

    # Fall back to cleaned top-level name
    return cleaned_top or top_name


def _count_files_in_tree(path: str, cache: Optional[dict] = None) -> int:
    """Count all files recursively in a directory.

    Accepts an optional per-plan ``cache`` dict (finding #71) so a folder whose
    file count is needed more than once during a single build_reorganize_plan
    (e.g. a card subtree that is also reached by the audio/photo finders) is
    walked only once. Keyed on the resolved path; results are identical to an
    uncached count. The cache is plan-scoped (created fresh per build) so it
    never goes stale across reorganize runs that move files between builds.
    """
    if cache is not None:
        try:
            key = os.path.realpath(path)
        except OSError:
            key = path
        if key in cache:
            return cache[key]
    count = 0
    for _, _, files in os.walk(path):
        count += len(files)
    if cache is not None:
        cache[key] = count
    return count


def _audio_stems_in_tree(path: str, extensions: set) -> set:
    """Collect lower-cased basename stems (no extension) of audio files with the
    given extensions anywhere under `path`.

    Used to match an MP3 companion card to a SPECIFIC recorder by stem overlap
    rather than date alone (findings #13 #42). Sound Devices / Zaxcom write the
    same scene/take/roll stem for the WAV and its MP3 mirror, so a real
    companion's stems overlap its recorder's WAV stems.
    """
    stems: set = set()
    for _r, _d, files in os.walk(path):
        for f in files:
            if f.startswith('.'):
                continue
            base, ext = os.path.splitext(f)
            if ext.lower() in extensions:
                stems.add(base.lower())
    return stems


def _parse_valid_date(year: int, month: int, day: int) -> Optional[str]:
    """
    Return "YYYYMMDD" iff (year, month, day) is a real calendar date AND the
    year is within a plausible shoot window (2000 .. current year + 1).
    Otherwise return None.

    This is the single validity gate for EVERY parsed date candidate — both
    ancestor folder names and clip filenames route through it (findings #18 #19
    #32 #33 #34 #43 #63 #64). It rejects:
      - impossible calendar dates (month 55, day 80, Feb 30, Feb 29 non-leap)
      - out-of-window years (2099, 1998)
    """
    max_year = datetime.now().year + 1
    if year < 2000 or year > max_year:
        return None
    try:
        datetime(year, month, day)
    except ValueError:
        return None
    return f"{year:04d}{month:02d}{day:02d}"


def _ancestor_chain(path: Path, scan_root=None) -> List[Path]:
    """path itself then its ancestors, stopping AT scan_root (included) when
    path sits inside it; every ancestor otherwise."""
    chain = [path] + list(path.parents)
    if scan_root is None:
        return chain
    try:
        root = os.path.normcase(os.path.realpath(str(scan_root)))
        real = [os.path.normcase(os.path.realpath(str(p))) for p in chain]
    except (OSError, ValueError):
        return chain
    if root not in real:
        return chain
    return chain[:real.index(root) + 1]


def _extract_date_from_ancestors(path: Path, scan_root=None) -> Optional[str]:
    """
    Walk up from a path looking for a VALID date in folder names.
    Returns YYYYMMDD format or None. The nearest (most-specific) ancestor
    with a valid date wins — the walk starts at `path` itself and moves up.

    Every candidate is validated via _parse_valid_date (real calendar date +
    plausible year window), so bogus tokens like 'Order_20255512' (month 55),
    'serial_20999999' (year 2099) or resolution strings are rejected and the
    walk continues (findings #18 #32 #43).

    With a scan_root the walk stops at it: a dated folder ABOVE the scanned
    shoot folder never dates the cards inside it.
    """
    for parent in _ancestor_chain(Path(path), scan_root):
        name = parent.name
        # Try YYYY_MM_DD format first (most explicit).
        m = _DATE_UNDERSCORE.search(name)
        if m:
            d = _parse_valid_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if d:
                return d
        # Try compact YYYYMMDD format.
        m = _DATE_COMPACT.search(name)
        if m:
            d = _parse_valid_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if d:
                return d
    return None


def _collect_valid_clip_dates(clips: list) -> List[str]:
    """
    Return the list of VALID "YYYYMMDD" dates parsed from clip filenames.

    Cinema cameras embed YYMMDD in clip names after the card+clip ID:
        A001C001_260203N5_CANON.CRM  →  260203  →  20260203

    The 2-digit year is mapped to 20YY then validated via _parse_valid_date —
    no 20XXXXXX value is hard-accepted blindly. '991231' → 2099 is rejected;
    a YY beyond now+1 (e.g. '301231' → 2030 when now is 2026) is rejected
    (findings #19 #63). Values may repeat (one per matching clip) so the
    caller can compute a median for outlier removal.
    """
    dates: List[str] = []
    for clip in clips:
        m = _CLIP_DATE_PATTERN.search(clip.filename)
        if not m:
            continue
        yymmdd = m.group(1)
        year = 2000 + int(yymmdd[0:2])
        month = int(yymmdd[2:4])
        day = int(yymmdd[4:6])
        d = _parse_valid_date(year, month, day)
        if d:
            dates.append(d)
    return dates


def _parse_yyyymmdd(d) -> datetime:
    """``datetime.strptime(d, "%Y%m%d")``, fast for the 8-ASCII-digit strings
    the date helpers pass. For exactly 8 ASCII digits strptime can only accept
    the YYYY/MM/DD split (a 1-digit month or day leaves unconverted data), and
    datetime() raises ValueError on the same invalid dates. Anything else goes
    through strptime unchanged (same result / same exception)."""
    if type(d) is str and len(d) == 8 and d.isascii() and d.isdigit():
        return datetime(int(d[0:4]), int(d[4:6]), int(d[6:8]))
    return datetime.strptime(d, "%Y%m%d")


def _select_date_after_outlier_removal(dates: List[str]) -> Optional[str]:
    """
    From a list of valid "YYYYMMDD" dates, drop outliers then return the
    EARLIEST survivor.

    Algorithm (findings #19 #64):
      1. If 0 dates → None; if 1 → that date.
      2. Compute the MEDIAN date.
      3. DROP any candidate more than 3 days from the median. This discards a
         single battery-reset / mis-clocked clip (e.g. one 20000101 among many
         20260203) while still tolerating timezone drift across midnight.
      4. Return MIN (earliest) of the survivors.
    """
    if not dates:
        return None
    if len(dates) == 1:
        return dates[0]

    parsed = sorted(_parse_yyyymmdd(d) for d in dates)
    n = len(parsed)
    median = parsed[n // 2] if n % 2 == 1 else parsed[(n // 2) - 1]

    survivors = [
        dt for dt in parsed
        if abs((dt - median).days) <= 3
    ]
    if not survivors:  # defensive — median is always within 3 days of itself
        survivors = parsed
    return min(survivors).strftime("%Y%m%d")


def _extract_date_from_clip_filenames(clips: list) -> Optional[str]:
    """
    Extract the shoot date from clip filenames: earliest VALID clip date after
    outlier removal. See _collect_valid_clip_dates and
    _select_date_after_outlier_removal (findings #18 #19 #63 #64).
    """
    return _select_date_after_outlier_removal(_collect_valid_clip_dates(clips))


def _recorder_from_name(name: str) -> Optional[str]:
    """Return a recorder model iff `name` contains a recognized recorder token
    as a BOUNDED word (\\b…\\b). Returns None otherwise.

    Used only against the audio card's OWN name and its immediate CHILD folder
    names — never ancestors/job/volume (finding #10).
    """
    m = _SD_RECORDER_PATTERN.search(name)
    if m:
        return m.group(1).replace('-', '').replace(' ', '')
    m = _ZAXCOM_RECORDER_PATTERN.search(name)
    if m:
        return m.group(1).replace(' ', '')
    m = _TRACKE_PATTERN.search(name)
    if m:
        return "TrackE"
    return None


def _detect_recorder_model(audio_folder: Path) -> str:
    """
    Detect the audio recorder model.

    SCOPE (finding #10): a recognized recorder token is only trusted from the
    audio card's OWN folder name or its IMMEDIATE CHILD folder names — never
    arbitrary ancestors, the job name, or the volume name. A bare number/word
    in a parent (e.g. "/Volumes/ado-833-paypal/", job "Nova Scotia 2026") must
    NOT decide the recorder. Recorder marker files on the card (MHL/CSV sound
    reports, SDINFO.JSON) are an independent, authoritative signal. With no real
    recorder evidence we return the generic "Unknown_Recorder".
    """
    # Card's OWN name only (NOT ancestors — finding #10).
    own = _recorder_from_name(audio_folder.name)
    if own:
        return own

    # Immediate CHILD folder names only (recorder card often named like "833 SD1").
    try:
        for child in audio_folder.iterdir():
            if child.is_dir():
                child_model = _recorder_from_name(child.name)
                if child_model:
                    return child_model
    except OSError:
        pass

    # Check files in the folder for recorder clues.
    # MHL filenames from OffShoot contain the card label, e.g.
    # "OffShoot Media Hash List - ... - 833 SD1 - EMO Main.mhl"
    # Sound Devices CSV sound reports start with "SOUND REPORT".
    # Zaxcom CSV sound reports start with "Zaxcom Sound Report".
    # DevaMirror.log indicates a Zaxcom Deva mirror card.
    # Prefer specific model (from MHL/CSV) over generic fallback.
    has_sd_csv = False
    zaxcom_model = None
    try:
        for f in audio_folder.iterdir():
            if f.is_dir():
                continue
            if f.name == 'DevaMirror.log':
                # Zaxcom Deva mirror card — but the actual recorder might be
                # a Nova or Nomad, so check CSV first for specific model
                if not zaxcom_model:
                    zaxcom_model = "Zaxcom"
            if f.suffix.lower() == '.mhl':
                m = _SD_RECORDER_PATTERN.search(f.stem)
                if m:
                    return m.group(1).replace('-', '').replace(' ', '')
                m = _ZAXCOM_RECORDER_PATTERN.search(f.stem)
                if m:
                    return m.group(1).replace(' ', '')
            if f.suffix.lower() == '.csv':
                try:
                    with open(f, 'r', errors='ignore') as fh:
                        first_line = fh.readline()
                        if first_line.startswith('SOUND REPORT'):
                            has_sd_csv = True
                        elif first_line.startswith('Zaxcom Sound Report'):
                            # Second line has model: "Sound Report created by Zaxcom NOVA1"
                            second_line = fh.readline()
                            m = _ZAXCOM_CSV_PATTERN.search(second_line)
                            if m:
                                zaxcom_model = m.group(1).replace(' ', '')
                            else:
                                zaxcom_model = "Zaxcom"
                except OSError:
                    pass
    except OSError:
        pass

    if zaxcom_model:
        return zaxcom_model

    if has_sd_csv:
        return "SoundDevices"

    # Check for SDINFO.JSON in subdirectories — an authoritative Sound Devices
    # marker file ON the card (finding #10: a real recorder signal, not an
    # ancestor name guess).
    for root, dirs, files in os.walk(str(audio_folder)):
        if "SDINFO.JSON" in files or "SDINFO.json" in files:
            # The model may be in the SDINFO folder's parent name, but ONLY
            # trust that name when it is WITHIN the card subtree — never reach
            # up to the card's own parent/ancestor (finding #10).
            sd_folder = Path(root).parent
            try:
                within = (sd_folder == audio_folder
                          or sd_folder.is_relative_to(audio_folder))
            except (ValueError, AttributeError):
                within = False
            if within:
                m = _SD_RECORDER_PATTERN.search(sd_folder.name)
                if m:
                    return m.group(1).replace('-', '').replace(' ', '')
            return "SoundDevices"
        # Don't recurse too deep — prune subdirs instead of breaking
        if len(Path(root).relative_to(audio_folder).parts) > 3:
            dirs[:] = []

    return "Unknown_Recorder"


_COMMON_PRUNE_SUFFIXES = ('_Proxy', '_Reports')


def _keep_walk_dir(d: str) -> bool:
    """The pruning every reorganize finder shares: hidden, ``*_Proxy`` and
    ``*_Reports`` dirs are never descended into."""
    return not d.startswith('.') and not d.endswith(_COMMON_PRUNE_SUFFIXES)


def _walk_pruned_common(input_path: str) -> List[Tuple[Tuple[str, ...], List[str], List[str]]]:
    """ONE os.walk of ``input_path`` with the shared pruning, recorded as
    (names below input_path, kept child dirs, files) in walk order.

    _find_audio_folders / _find_photo_folders / _find_unclassified_media_folders
    each used to walk the whole tree themselves; build_reorganize_plan now walks
    once and hands them this list. Each finder replays its own extra pruning
    over it (_replay_walk), so the roots it sees, and their order, are exactly
    what its own os.walk produced."""
    out: List[Tuple[Tuple[str, ...], List[str], List[str]]] = []
    names_of: Dict[str, Tuple[str, ...]] = {}
    for root, dirs, files in os.walk(input_path):
        dirs[:] = [d for d in dirs if _keep_walk_dir(d)]
        names: Tuple[str, ...] = names_of.pop(root, ()) if out else ()
        # os.walk builds each child root as os.path.join(root, name).
        for d in dirs:
            names_of[os.path.join(root, d)] = names + (d,)
        out.append((names, list(dirs), files))
    return out


def _replay_walk(top, walk_entries, prune_names=()):
    """Yield (root, dirs, files, prune) exactly like ``os.walk(top)`` with the
    shared pruning plus ``prune_names`` (extra child-dir names to skip) —
    replayed from a _walk_pruned_common list of the same directory when one is
    given, else a live walk. ``prune()`` stops descent below the current root
    (a live walk's ``dirs[:] = []``)."""
    top_str = os.fspath(top)
    if walk_entries is None:
        for root, dirs, files in os.walk(top_str):
            dirs[:] = [d for d in dirs if _keep_walk_dir(d) and d not in prune_names]

            def _prune(_d=dirs):
                _d[:] = []
            yield root, dirs, files, _prune
        return
    # Entries come parent-before-child, so a root is skipped exactly when its
    # parent was skipped or pruned, or its own name is an extra pruned name.
    no_descend: set = set()
    for names, dirs, files in walk_entries:
        if names and (names[:-1] in no_descend or names[-1] in prune_names):
            no_descend.add(names)
            continue
        root = os.path.join(top_str, *names) if names else top_str
        kept = [d for d in dirs if d not in prune_names]

        def _prune(_n=names):
            no_descend.add(_n)
        yield root, kept, files, _prune


def _find_audio_folders(
    input_path: str,
    exclude_paths: Optional[List[str]] = None,
    blocked_out: Optional[List[dict]] = None,
    count_cache: Optional[dict] = None,
    walk_entries: Optional[list] = None,
) -> List[dict]:
    """
    Scan for audio folders containing WAV/BWF files.
    walk_entries: an optional _walk_pruned_common(input_path) list, so the
      plan builder walks the tree once for all finders.
    exclude_paths: list of absolute paths to skip (e.g., video card folders).
    blocked_out: if provided, receives {source, reason, ...} dicts for audio
      folders whose subtree is NOT pure audio (contains video or unclassified
      media) so the caller can surface them instead of moving them
      (findings #11 #15). Such folders are NEVER returned as movable results.
    Returns list of dicts with keys: path, recorder_model, reel, date, file_count
    """
    results = []
    blocked = blocked_out if blocked_out is not None else []
    input_dir = Path(input_path).resolve()
    exclude_resolved = [Path(p).resolve() for p in (exclude_paths or [])]

    # Walk the tree looking for directories that contain audio files
    audio_dirs: set = set()

    # Hidden, proxy and report dirs are pruned by _replay_walk.
    for root, dirs, files, prune in _replay_walk(input_path, walk_entries):
        root_path = Path(root).resolve()

        # Skip directories inside excluded paths (video card trees)
        if any(root_path == ep or root_path.is_relative_to(ep)
               for ep in exclude_resolved):
            prune()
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
        # that's still within the input path and contains audio.
        #
        # PURITY GATE (findings #11 #15): never adopt an ancestor whose subtree
        # contains VIDEO or unclassified media. A reel-named ancestor like A001/
        # that also holds an undetected/corrupt video clip must NOT be engulfed
        # and moved into Audio/. We only walk UP onto a reel/recorder-named
        # ancestor when that ancestor's whole subtree is pure audio + sidecars;
        # otherwise we stop and keep the lower, pure level.
        card_root = audio_path
        organized_recorder = None
        for parent in audio_path.parents:
            if parent == input_dir or not parent.is_relative_to(input_dir):
                break
            # Already organized ({date}/Audio/{recorder}/{roll}): the roll is
            # the card; never climb into Audio/ or an Audio/{recorder} folder
            # holding every roll of that recorder.
            if parent.name.casefold() == "audio":
                break
            if parent.parent.name.casefold() == "audio":
                if parent == card_root.parent:
                    organized_recorder = parent.name
                break
            is_reel = bool(_SOUND_ROLL_PATTERN.match(parent.name)
                           or _REEL_PATTERN.match(parent.name)
                           or _SD_RECORDER_PATTERN.search(parent.name))
            if not is_reel:
                continue
            # Only adopt this ancestor if its ENTIRE subtree is pure audio.
            if _check_subtree_purity(str(parent), AUDIO_EXTENSIONS) is None:
                card_root = parent
                break
            # Impure ancestor (holds video / unclassified media): do not engulf
            # it. Stop walking up and keep the deepest pure level we have.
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

        # FINAL PURITY GATE (findings #11 #15): even after scoping the walk-up,
        # the chosen card_root subtree must be ONLY audio + sidecars before we
        # plan a wholesale move of it. If it still holds video or unclassified
        # media (e.g. the audio sits directly in a reel folder beside an
        # undetected clip), refuse to move it and surface it as blocked.
        impurity = _check_subtree_purity(str(card_root), AUDIO_EXTENSIONS)
        if impurity is not None:
            reason = ("unclassified-media"
                      if impurity == _PURITY_UNKNOWN
                      else "audio folder contains video media")
            blocked.append({
                "source": str(card_root),
                "destination": "",
                "media_type": "audio",
                "camera_model": "",
                "reel": card_root.name,
                "date": "",
                "reason": reason,
            })
            continue

        # Extract metadata
        recorder = _detect_recorder_model(card_root)
        # A roll already filed under Audio/{recorder}/ whose own name carries
        # no recorder clue keeps the recorder folder it is filed under, so a
        # re-run sees it in place instead of moving it to Unknown_Recorder.
        if organized_recorder and (not recorder or recorder == "Unknown_Recorder"):
            recorder = sanitize_label(organized_recorder, fallback="Unknown_Recorder")
        date = _extract_date_from_ancestors(card_root, scan_root=input_dir)

        # Fallback: check MHL files for offload date (written by the
        # Mac's clock, so reliable even if recorder clock was wrong).
        # The dashed date is validated as a real calendar date in a plausible
        # year window before being accepted (findings #32 #43).
        if not date:
            try:
                for _f in card_root.iterdir():
                    if _f.suffix.lower() == '.mhl':
                        m = _DATE_DASHED.search(_f.stem)
                        if m:
                            d = _parse_valid_date(
                                int(m.group(1)), int(m.group(2)), int(m.group(3))
                            )
                            if d:
                                date = d
                                break
            except OSError:
                pass

        # Last resort: EARLIEST modification time across ALL audio files on the
        # card (not the first one by walk order — finding #34).
        if not date:
            mtimes = []
            try:
                for _r, _, _fs in os.walk(str(card_root)):
                    for _f in _fs:
                        if os.path.splitext(_f)[1].lower() in AUDIO_EXTENSIONS:
                            try:
                                mtimes.append(
                                    os.path.getmtime(os.path.join(_r, _f))
                                )
                            except OSError:
                                pass
            except OSError:
                pass
            if mtimes:
                date = datetime.fromtimestamp(min(mtimes)).strftime('%Y%m%d')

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
            "file_count": _count_files_in_tree(str(card_root), count_cache),
            "is_mp3_card": False,
        })

    return results


# Raw stills extensions → likely manufacturer. These count as photos in their
# normal structures regardless of DCIM (mirrors PhotoDetector._RAW_EXT_MAP).
_RAW_STILLS_EXT_MAP = {
    '.cr2': 'Canon', '.cr3': 'Canon', '.arw': 'Sony',
    '.nef': 'Nikon', '.raf': 'Fujifilm', '.orf': 'Olympus',
}
# Bare image extensions that ONLY count as photos inside a DCIM stills
# structure (mirrors PhotoDetector: a random .jpg/.heic/.dng without structure
# is not a photo). .dng outside DCIM is a CinemaDNG / drone raw motion frame,
# NOT a still (finding #14).
_DCIM_ONLY_PHOTO_EXT = {'.jpg', '.jpeg', '.heif', '.heic', '.dng'}
# Extensions that may legitimately ride along inside a photo card root.
_PHOTO_PURE_OK = PHOTO_EXTENSIONS | SIDECAR_EXTENSIONS


def _is_photo_file(filename: str, in_dcim: bool) -> bool:
    """Mirror PhotoDetector.collect_evidence (finding #14):
      - raw stills (.cr2/.cr3/.arw/.nef/.raf/.orf) → photo anywhere
      - .jpg/.jpeg/.heif/.heic/.dng → photo ONLY inside a DCIM structure
    A .dng numbered sequence OUTSIDE DCIM is video-style motion, never a photo.
    """
    if filename.startswith('.'):
        return False
    ext = os.path.splitext(filename)[1].lower()
    if ext in _RAW_STILLS_EXT_MAP:
        return True
    if ext in _DCIM_ONLY_PHOTO_EXT:
        return in_dcim
    return False


def _is_same_or_nested(a: Path, b: Path) -> bool:
    """True when resolved paths a and b are equal or one contains the other."""
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _find_photo_folders(
    input_path: str,
    exclude_paths: List[str] = None,
    blocked_out: Optional[List[dict]] = None,
    count_cache: Optional[dict] = None,
    video_card_paths: Optional[List[str]] = None,
    walk_entries: Optional[list] = None,
) -> List[dict]:
    """
    Find folders containing photos under the input path.
    Returns list of dicts with path, camera_model, date, file_count.

    Photos mirror PhotoDetector's stance (finding #14): raw stills count
    anywhere; .jpg/.heic/.dng only inside DCIM. A folder of .dng frames OUTSIDE
    DCIM (CinemaDNG / drone raw motion) is NOT a photo move and is left for the
    video pipeline.

    card_root scoping (finding #12): for a photo under {X}/DCIM/100XXX/, the
    card_root is the DCIM folder itself — or DCIM's immediate parent ONLY when
    that parent contains nothing but DCIM. Never the grandparent with unrelated
    siblings (notes/, deliverables/). The chosen card_root subtree is validated
    to contain only photos + sidecars; otherwise it is scoped down to the
    photo-bearing folder, or blocked.

    blocked_out: receives {source, reason, ...} dicts for photo card roots that
    cannot be safely scoped to a pure-photo subtree (findings #12 #15).

    video_card_paths (finding #38): a photo move must never overlap a video
    card move. Stills inside a video card folder (same folder or below) are
    left to ride along with the card's own move; a photo root that CONTAINS a
    video card is scoped down to the photo-bearing folder, or skipped when
    that folder overlaps the card too. Otherwise the video move runs first,
    drags the stills along, and the photo move fails with ENOENT.
    """
    input_dir = Path(input_path).resolve()
    exclude = {str(Path(p).resolve()) for p in (exclude_paths or [])}
    video_roots = [Path(p).resolve() for p in (video_card_paths or [])]

    def _overlaps_video(path: Path) -> bool:
        rp = path.resolve()
        return any(_is_same_or_nested(rp, vp) for vp in video_roots)
    blocked = blocked_out if blocked_out is not None else []
    results = []
    seen_roots: set = set()

    # Besides hidden / _Proxy / _Reports, skip directories that contain
    # non-photo images:
    # - Reports/Report Data: OffShoot/ShotPut report thumbnails
    # - THMBNL: Sony camera thumbnail directory (inside M4ROOT)
    # - Transfer Logs: OffShoot transfer logs
    # - PRIVATE: Sony camera system directory
    # walk_entries (optional) is a _walk_pruned_common(input_path) list.
    for root, dirs, files, _prune in _replay_walk(
            input_dir, walk_entries,
            prune_names=('Reports', 'Report Data', 'Transfer Logs',
                         'THMBNL', 'PRIVATE')):

        root_path = Path(root)
        in_dcim = root_path.name == "DCIM" or any(
            p.name == "DCIM" for p in root_path.parents
        )

        # Check if this folder contains real photo files (DCIM-aware — #14).
        photo_files = [f for f in files if _is_photo_file(f, in_dcim)]
        if not photo_files:
            continue

        # Find the card root for this photo folder (finding #12).
        # Default: the photo-bearing folder itself.
        photo_folder = root_path
        card_root = root_path
        # Locate the DCIM folder in this path (self or an ancestor).
        dcim_dir = None
        if root_path.name == "DCIM":
            dcim_dir = root_path
        else:
            for parent in root_path.parents:
                if parent.name == "DCIM":
                    dcim_dir = parent
                    break
        if dcim_dir is not None:
            # Scope to DCIM itself, NOT its grandparent. Climb to DCIM's
            # immediate parent ONLY when that parent holds nothing but DCIM
            # (the card is a pure stills card), so we never drag unrelated
            # siblings (notes/, deliverables/) into Photos/.
            #
            # The climb decision is EXHAUSTIVE about siblings (HOLE 1): we climb
            # ONLY when the parent holds literally nothing but DCIM. ANY other
            # sibling entry — including a hidden (dot) or ``*_Proxy`` dir that
            # could stash media — blocks the climb, because climbing would
            # os.rename that sibling into Photos/. (.DS_Store is the sole
            # ignorable entry.)
            card_root = dcim_dir
            dcim_parent = dcim_dir.parent
            # Already filed: Photos/{camera}/DCIM (standard / date_only) or
            # Photos/{camera}/{YYYYMMDD}/DCIM (camera_first).
            organized_parent = (
                dcim_parent.parent.name.casefold() == "photos"
                or (bool(_EIGHT_DIGIT_DATE_RE.match(dcim_parent.name))
                    and dcim_parent.parent.parent.name.casefold() == "photos"))
            try:
                other_entries = [
                    e for e in dcim_parent.iterdir()
                    if e.name != "DCIM" and e.name != ".DS_Store"
                ]
                # A DCIM/ already filed at Photos/{camera}/DCIM: its parent is
                # the camera folder (every card of that camera), never a card.
                only_dcim = (not other_entries
                             and not organized_parent
                             and dcim_parent.is_relative_to(input_dir))
            except OSError:
                only_dcim = False
            if only_dcim:
                card_root = dcim_parent

        # Never overlap a video card move (finding #38).
        if video_roots and _overlaps_video(card_root):
            if card_root != photo_folder and not _overlaps_video(photo_folder):
                card_root = photo_folder
                dcim_dir = None
            else:
                continue

        # Skip if already handled as video card / unclassified-media exclusion.
        if str(card_root.resolve()) in exclude:
            continue
        if str(card_root) in seen_roots:
            continue

        # PURITY GATE (findings #12 #15): the card_root we move wholesale must
        # contain ONLY photos + sidecars. If a wider card_root (the only-DCIM
        # parent) is impure, scope down to DCIM; if DCIM/photo_folder is still
        # impure, refuse to move and surface as blocked.
        if _check_subtree_purity(str(card_root), _PHOTO_PURE_OK) is not None:
            scoped = dcim_dir if dcim_dir is not None else photo_folder
            if scoped != card_root and \
                    _check_subtree_purity(str(scoped), _PHOTO_PURE_OK) is None:
                card_root = scoped
            else:
                impurity = _check_subtree_purity(str(card_root), _PHOTO_PURE_OK)
                reason = ("unclassified-media"
                          if impurity == _PURITY_UNKNOWN
                          else "photo folder contains video media")
                blocked.append({
                    "source": str(card_root),
                    "destination": "",
                    "media_type": "photo",
                    "camera_model": "",
                    "reel": card_root.name,
                    "date": "",
                    "reason": reason,
                })
                seen_roots.add(str(card_root))
                continue

        if str(card_root.resolve()) in exclude or str(card_root) in seen_roots:
            continue
        seen_roots.add(str(card_root))

        # Determine camera model from raw extension.
        camera_model = "Unknown"
        for f in photo_files:
            mfr = _RAW_STILLS_EXT_MAP.get(os.path.splitext(f)[1].lower())
            if mfr:
                camera_model = mfr
                break

        date = _extract_date_from_ancestors(card_root, scan_root=input_dir)
        file_count = _count_files_in_tree(str(card_root), count_cache)

        results.append({
            "path": str(card_root),
            "camera_model": camera_model,
            "date": date,
            "file_count": file_count,
        })

    return results


def _extract_mhl_card_label(card_path: Path) -> Optional[str]:
    """
    Extract the card label from an OffShoot MHL filename.

    OffShoot MHL format:
      "OffShoot Media Hash List - 2025-12-04 at 13.14.47 - C001R3HC - EMO Main.mhl"

    The card label is the second-to-last segment between " - " delimiters.
    This is the name the DIT gave the card in OffShoot, which preserves the
    camera's original naming (e.g. "C001R3HC", "CanonA001").
    """
    try:
        for f in card_path.iterdir():
            if f.suffix.lower() == '.mhl' and 'OffShoot' in f.name:
                parts = f.stem.split(' - ')
                if len(parts) >= 4:
                    # Untrusted filename text becomes a folder name (L7).
                    label = sanitize_label(parts[-2].strip(), fallback="")
                    return label or None
    except OSError:
        pass
    return None


# Generic card names that cameras or OSes assign — not meaningful for identification.
# The Sony FX3 is notorious for formatting every card as "Untitled".
_GENERIC_CARD_NAMES = frozenset({
    'untitled', 'no name', 'noname', 'eos_digital', 'canon',
    'nikon', 'sony', 'card', 'memory card', 'sd card',
})

# A camera-model token shape: letters then digits, with an optional trailing
# model qualifier (e.g. "C400", "C500Mk2", "R5C", "FX30", "A7S3", "C70").
# Used to tighten the DIT {Letter}_{Model} mismatch rule so editor/organizational
# suffixes (Selects, RoughCut, MAIN, BROLL, Day1, 001) are NOT treated as a
# (wrong) camera model and collapsed to card_id (findings #36 #70).
_MODEL_TOKEN_PATTERN = re.compile(
    r'^[A-Za-z]{1,6}\d{1,4}([A-Za-z]{1,3}\d{0,2})?$'
)
# Known cinema body names that are pure-alpha (no digit) but ARE real models.
_PURE_ALPHA_MODELS = frozenset({
    'alexa', 'amira', 'venice', 'raptor', 'komodo', 'helium',
    'monstro', 'gemini', 'dragon', 'epic', 'weapon', 'pocket',
})
# Common editor/organizational suffixes that look model-shaped but are NOT
# camera models (e.g. "Day1", "Cam1"). Never collapse these to card_id.
_NON_MODEL_SUFFIX_WORDS = frozenset({
    'day1', 'day2', 'day3', 'day4', 'day5', 'cam1', 'cam2', 'cam3',
    'roll1', 'roll2', 'set1', 'set2', 'take1', 'take2', 'v1', 'v2',
})


def _looks_like_camera_model(token: str) -> bool:
    """True iff `token` looks like a real camera-model identifier (finding
    #36/#70). A genuine model has letters+digits (C400, C500Mk2, R5C, FX30) or
    is a known pure-alpha cinema body (ALEXA, VENICE). Editor labels (Selects,
    RoughCut, MAIN, BROLL, Day1) are NOT models, so the {Letter}_{Model}
    DIT-mismatch rename must not fire on them.
    """
    t = token.strip().lower()
    if not t:
        return False
    if t in _NON_MODEL_SUFFIX_WORDS:
        return False
    if t in _PURE_ALPHA_MODELS:
        return True
    return bool(_MODEL_TOKEN_PATTERN.match(t))


def _get_clean_card_name(
    card_path: Path, card_id: str, camera_label: str = "",
) -> str:
    """
    Get a clean card folder name, stripping DIT-appended job metadata
    while preserving the camera's original card identity.

    Priority:
    1. MHL card label (most reliable — DIT's own label for the card)
    2. card_id if the folder has a generic name (e.g. "Untitled" from FX3)
    3. card_id if the folder contains a mismatched camera model
    4. Original folder name if it doesn't look like it has DIT suffixes
    5. card_id as last resort
    """
    folder_name = card_path.name

    # Try MHL first — OffShoot MHL files contain the original card label
    mhl_label = _extract_mhl_card_label(card_path)
    if mhl_label:
        return mhl_label

    # Replace generic/meaningless card names with the detected card_id.
    # The FX3 formats every card as "Untitled", but clip filenames like
    # "C001C001_260219ZK.MP4" contain the real reel number (C001).
    if folder_name.lower().strip() in _GENERIC_CARD_NAMES:
        return card_id

    # Folder is named after the camera model (DIT convention): use card_id
    # as the reel identifier so the destination isn't {Model}/{Model}/.
    #
    # Collapse ONLY when the folder is EXACTLY the model, or the model followed
    # by a DIT-suffix SEPARATOR ("C500Mk2_Backup" → C500Mk2 + "_"). Finding #65:
    # a bare startswith() with min-length-2 over-collapsed short labels —
    # "A7C001_..." (a clip-named folder) startswith "A7", and the reverse
    # cl.startswith(fn) direction let a 2-char folder "A7" swallow label "A7S3".
    # Distinct day/roll folders for one body ("FX9_Day1", "R5_Selects") must NOT
    # all be rewritten onto one card_id. The separator boundary keeps genuine
    # "{Model}{sep}{DIT-suffix}" folders collapsing while leaving "A7C001..."
    # (model immediately followed by a clip token, no separator) intact.
    if camera_label and len(folder_name) >= 2 and len(camera_label) >= 2:
        fn_upper = folder_name.upper()
        cl_upper = camera_label.upper()
        if fn_upper == cl_upper or re.match(
            re.escape(cl_upper) + r'[-_ ]', fn_upper
        ):
            return card_id

    # Check for DIT naming pattern: {Letter}_{Model} or {Letter}_CAM_{Model}
    # (e.g., "A_C400", "B_CAM_C500"). Only treat this as a DIT model label —
    # and only rename to card_id on a GENUINE model mismatch — when the embedded
    # token actually LOOKS like a camera model (findings #36 #70). Editor /
    # organizational suffixes ("A_Selects", "A_ROLL", "A_BTS", "A_Day1", "A_001")
    # are NOT models, so they are preserved as distinct folder names rather than
    # all collapsing onto the same card_id and merging distinct offloads.
    if camera_label:
        dit_model_match = re.match(
            r'^[A-Z]_(?:CAM_)?(.+)$', folder_name, re.IGNORECASE
        )
        if dit_model_match:
            dit_model = dit_model_match.group(1)
            if (_looks_like_camera_model(dit_model)
                    and dit_model.upper() not in camera_label.upper()):
                # Genuine wrong-model DIT label → use the card_id reel.
                return card_id

    # If the folder name doesn't start with the card ID + separator,
    # it probably wasn't modified by a DIT — keep as-is
    if not re.match(re.escape(card_id) + r'[-_ ]', folder_name, re.IGNORECASE):
        return folder_name

    # Folder starts with card_id + separator — likely has DIT suffix.
    # Fall back to card_id since we can't reliably distinguish the
    # camera's own suffix from DIT metadata without an MHL.
    return card_id


def _make_review_item(card: CardInfo) -> dict:
    """Build a JSON-safe needs-review entry for a card the engine refuses to
    auto-route (Phase 0 — findings #1 #15 #16 #17 #23 #31).

    Shape (stable contract for Swift + tests):
      {
        "card_id": str,
        "camera_type": str,          # ecosystem type
        "source": str,               # absolute card folder path
        "suggested_label": str,      # current best label (UI default)
        "review_reason": str,        # e.g. "conflicting:RED/Blackmagic"
        "candidates": [ {"camera_type": str, "camera_label": str}, ... ],
        "clip_count": int,
      }
    """
    return {
        "card_id": card.card_id,
        "camera_type": card.camera_type,
        "source": str(card.card_folder),
        "suggested_label": card.suggested_label or card.camera_label or card.camera_type,
        "review_reason": card.review_reason,
        "candidates": [
            {"camera_type": ct, "camera_label": cl}
            for ct, cl in (card.candidates or [])
        ],
        "clip_count": len(card.clips),
    }


def _find_unclassified_media_folders(
    input_path: str,
    card_paths: List[str],
    walk_entries: Optional[list] = None,
) -> List[Tuple[str, str]]:
    """Unclassified-media safety net (finding #15).

    Compute, INDEPENDENTLY of the card scan, the set of folders that directly
    contain VIDEO or unknown/foreign media but are NOT part of any detected
    camera card (corrupt clips, new/unsupported codecs, .mov files with no
    Blackmagic marker or ALE that the detectors returned None for).

    These folders must be kept out of the audio/photo walk-ups (so a stray
    companion .wav/.jpg cannot drag the unrecognized video into Audio/ or
    Photos/) and surfaced as blocked so the user sees them instead of having
    them silently swept or left to cleanup.

    A `.dng` file that is NOT under a /DCIM/ ancestor is treated as foreign
    motion media (CinemaDNG / drone raw sequence — HOLE 2), so a folder of bare
    `.dng` frames with no DCIM and no companion is surfaced here instead of
    silently dropping out of the pipeline. Raw stills and DCIM `.dng` are still
    legitimate photos and are NOT flagged.

    Pure-audio and pure-photo folders are intentionally NOT flagged here — they
    are handled (with their own purity gates) by the audio/photo passes.

    Returns a sorted list of (absolute_folder_path, reason) tuples.
    """
    input_dir = Path(input_path).resolve()
    card_resolved = [Path(p).resolve() for p in card_paths]
    # .dng is a legitimate photo ONLY inside DCIM; treat it as foreign here so
    # the DCIM check below decides. Everything else photo/audio stays allowed.
    allowed = (AUDIO_EXTENSIONS | PHOTO_EXTENSIONS) - {'.dng'}
    flagged: Dict[str, str] = {}

    # _replay_walk mirrors the finders' pruning of non-media housekeeping dirs
    # (walk_entries: optional _walk_pruned_common(input_path) list).
    for root, dirs, files, prune in _replay_walk(input_path, walk_entries):
        root_path = Path(root).resolve()

        # Skip anything inside a detected video card tree — that media is
        # already accounted for and will be moved as a video card.
        if any(root_path == cp or root_path.is_relative_to(cp)
               for cp in card_resolved):
            continue
        # P2 CONTENTS/{AUDIO,CLIP,ICON,PROXY,VOICE} belong to their card: when
        # the card was detected they're inside its tree (above); otherwise its
        # CONTENTS/VIDEO is flagged on its own, and the icons / audio essence
        # are not separate unclassified media.
        if _is_p2_companion_dir(root_path):
            prune()
            continue

        in_dcim = root_path.name == "DCIM" or any(
            p.name == "DCIM" for p in root_path.parents
        )

        # Does THIS folder directly hold disqualifying media (video or
        # unknown/foreign)? Audio-only and photo-only folders return None via
        # their allowed sets, so they are not flagged.
        reason = None
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if ext == '.dng':
                # A .dng OUTSIDE DCIM is a motion frame, not a still (HOLE 2).
                if not in_dcim and not f.startswith('.'):
                    reason = "unclassified-media: dng-sequence"
                    break
                continue  # DCIM .dng is a real photo — not flagged.
            if in_camera_proxy_reason(os.path.join(root, f)):
                # A camera-written proxy is recognized media, not unclassified:
                # it travels with its card (see _in_camera_proxy_companions) or
                # stays put. Purity checks still treat it as VIDEO, so audio /
                # photo walk-ups can never engulf it.
                continue
            cls = _file_purity_class(f, allowed)
            if cls is not None:  # _PURITY_VIDEO or _PURITY_UNKNOWN
                reason = "unclassified-media"
                break
        if reason is not None:
            # Prefer the most specific reason if a folder hits both.
            if (str(root_path) not in flagged
                    or reason != "unclassified-media"):
                flagged[str(root_path)] = reason

    return sorted(flagged.items())


def _proxy_folder_source_stems(folder: Path, cache: Dict[str, Optional[frozenset]]
                               ) -> Optional[frozenset]:
    """If ``folder`` holds ONLY in-camera proxies (+ sidecar/metadata), the
    casefolded stems of the originals they mirror; else None. Stops at the first
    disqualifying file (a real card folder fails within a listing or two) and is
    memoized per plan, so each sibling folder is walked at most once."""
    key = str(folder)
    if key in cache:
        return cache[key]
    stems = set()
    verdict: Optional[frozenset] = None
    pure = True
    for dirpath, _dirs, files in os.walk(folder):
        for f in files:
            fp = os.path.join(dirpath, f)
            f_ext = os.path.splitext(f)[1].lower()
            if ((f_ext in VIDEO_EXTENSIONS or f_ext in IN_CAMERA_PROXY_EXTENSIONS)
                    and in_camera_proxy_reason(fp)):
                stems.add(in_camera_proxy_source_stem(fp).casefold())
            elif _file_purity_class(f, frozenset()) is not None:
                pure = False  # an original, audio, or unknown media
                break
        if not pure:
            break
    if pure and stems:
        verdict = frozenset(stems)
    cache[key] = verdict
    return verdict


def _in_camera_proxy_companions(card: CardInfo, card_path: Path, within: Path,
                                cache: Dict[str, Optional[frozenset]]
                                ) -> List[Path]:
    """Sibling folders of ``card_path`` that hold ONLY this card's in-camera
    proxies — e.g. a DIT's ``CanonF_0001_InCamProxy`` beside ``CanonF_0001`` —
    so they move with the card instead of being stranded in the old layout.

    Fail-safe: a sibling qualifies only when EVERY video file in its subtree is
    an in-camera proxy of one of THIS card's clips, it holds nothing else but
    sidecar/metadata, and it lies inside the scanned folder. Anything else
    (another card's proxies, a stray original, audio) stays where it is.
    """
    clip_stems = {Path(c.path).stem.casefold() for c in card.clips}
    out: List[Path] = []
    try:
        siblings = sorted(card_path.parent.iterdir())
    except OSError:
        return out
    for sib in siblings:
        name = sib.name
        if (name.startswith('.') or name.endswith('_Proxy')
                or name.endswith('_Reports') or sib == card_path):
            continue
        try:
            if not sib.is_dir() or not sib.resolve().is_relative_to(within):
                continue
        except OSError:
            continue
        stems = _proxy_folder_source_stems(sib, cache)
        if stems and stems <= clip_stems:
            out.append(sib)
    return out


# Destination layouts for build_reorganize_plan(folder_template=...).
#   standard     {job}/{date}/{media}/{camera}/{card}     (default)
#   date_only    {scan}/{date}/{media}/{camera}/{card}    (no job wrapper)
#   camera_first {job}/{camera}/{date}/{card}             (video)
#                {job}/{media}/{camera}/{date}/{card}     (audio, photos)
FOLDER_TEMPLATES = ("standard", "date_only", "camera_first")


def validate_folder_template(folder_template: Optional[str]) -> str:
    """Return the template name (None/"" → "standard"); ValueError if unknown."""
    name = folder_template or "standard"
    if name not in FOLDER_TEMPLATES:
        raise ValueError(
            f"Unknown folder_template {folder_template!r} "
            f"(expected one of: {', '.join(FOLDER_TEMPLATES)})")
    return name


def _template_dir(root: Path, folder_template: str, media: str,
                  model: str, date: str) -> Path:
    """The folder a card lands IN (its camera/recorder folder) for a template."""
    if folder_template == "camera_first":
        if media == "Videos":
            return root / model / date
        return root / media / model / date
    return root / date / media / model


def _unidentified_card_layout(cards: List[CardInfo]):
    """Split catch-all (scan-time unidentified) cards by how their folder sits
    relative to the other cards.

    Returns (riders, ancestors):
      riders    {id(card): host_card} — the unidentified clips live in (or
                under) another card's folder, so they already move with that
                card's folder; they get no move or review item of their own
                (two moves of one folder would collide or ENOENT).
      ancestors {id(card)} — the unidentified card's folder CONTAINS other
                cards. Moving it would drag those cards along, so it is
                blocked; no label can fix that.
    """
    riders: Dict[int, CardInfo] = {}
    ancestors: set = set()
    resolved = {id(c): Path(c.card_folder).resolve() for c in cards}
    for c in cards:
        if getattr(c.detection, "camera_type", None) != UNIDENTIFIED_CAMERA_TYPE:
            continue
        cp = resolved[id(c)]
        host = None
        for h in cards:
            if h is c or getattr(h.detection, "camera_type", None) == UNIDENTIFIED_CAMERA_TYPE:
                continue
            hp = resolved[id(h)]
            if cp == hp or cp.is_relative_to(hp):
                host = h
                break
        if host is not None:
            riders[id(c)] = host
            continue
        if any(o is not c and resolved[id(o)] != cp and resolved[id(o)].is_relative_to(cp)
               for o in cards):
            ancestors.add(id(c))
    return riders, ancestors


# A clip-filename date this far from the card's dated ancestor folder is not a
# plausible "shot just after midnight" drift: it is a camera whose clock was
# never set or was reset (Sony Venice 2 bodies boot at 2022-01-01).
_CLOCK_RESET_THRESHOLD_DAYS = 90


def _date_gap_days(a: str, b: str) -> Optional[int]:
    """Absolute day difference between two YYYYMMDD strings (None if invalid)."""
    try:
        da = _parse_yyyymmdd(a)
        db = _parse_yyyymmdd(b)
    except (TypeError, ValueError):
        return None
    return abs((da - db).days)


def _select_card_date(card: CardInfo, card_path: Path, scan_root=None
                      ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """The card's AUTOMATIC shoot date (ignores a user date override), plus the
    two signals it came from: ``(date, clip_date, ancestor_date)``.

    DATE SELECTION PRIORITY (findings #18 #19 #32 #33 #34 #39 #43 #63 #64).
    Clips are the authoritative signal (many corroborating data points), so
    they win over ancestor folder names:
      (a) earliest VALID clip-filename date after outlier removal
      (b) else a VALID ancestor folder-name date (nearest wins)
      (c) else the EARLIEST file mtime across ALL clips on the card
    A clip/ancestor disagreement is reported by build_reorganize_plan (a
    clock-reset warning past _CLOCK_RESET_THRESHOLD_DAYS), never acted on.
    """
    clip_date = _extract_date_from_clip_filenames(card.clips)
    if scan_root is None:
        scan_root = getattr(card, "scan_root", None)
    ancestor_date = _extract_date_from_ancestors(card_path, scan_root=scan_root)
    date = clip_date or ancestor_date
    if clip_date and ancestor_date and ancestor_date != clip_date:
        log.info("Date disagreement for card %s: clip=%s ancestor=%s "
                 "(using clip date)", card.card_id, clip_date, ancestor_date)
    if not date:
        # Last resort: earliest file modification time across ALL clips
        # (not clips[0], which is traversal-order-dependent — finding #34).
        mtimes = []
        for _clip in card.clips:
            try:
                mtimes.append(os.path.getmtime(_clip.path))
            except OSError:
                pass
        if mtimes:
            date = datetime.fromtimestamp(min(mtimes)).strftime('%Y%m%d')
    return date, clip_date, ancestor_date


# DCIM folder names are camera-generated counters + a brand/model tag
# (100CANON, 100MSDCF, 118NZ7_2, 100GOPRO, 100MEDIA) and restart on every
# card, so two DCIM cards sharing one is NOT evidence of two offloads of the
# same card (unlike a cinema reel such as A001).
_DCIM_STYLE_CARD_ID = re.compile(r'^\d{3}(?=[A-Z0-9_]*[A-Z])[A-Z0-9_]{3,8}$')
# A cinema / DIT reel (A001, B0012): never a DCIM counter, wherever it sits.
_CINEMA_REEL_ID = re.compile(r'^[A-Z]\d{3,4}$')


def _is_dcim_style_card(card: CardInfo) -> bool:
    """True when the card's identity comes from a generic DCIM folder name, or
    its clips live under a ``DCIM/`` folder INSIDE the card folder. A cinema
    reel id (A001) is never DCIM-style, even under a DCIM/ folder."""
    cid = (card.card_id or "").upper()
    if _CINEMA_REEL_ID.match(cid):
        return False
    if cid == "DCIM" or _DCIM_STYLE_CARD_ID.match(cid):
        return True
    folder = Path(card.card_folder)
    if folder.name.upper() == "DCIM":
        return True
    for clip in card.clips:
        try:
            rel = Path(clip.path).parent.relative_to(folder)
        except ValueError:
            continue
        if any(part.upper() == "DCIM" for part in rel.parts):
            return True
    return False


def _card_clip_signature(card: CardInfo) -> set:
    """{(file name casefolded, size)} for the card's clips with a known,
    non-zero size (from the clip's file_size when set, else stat)."""
    sig = set()
    for c in card.clips:
        size = getattr(c, "file_size", 0) or 0
        if not size:
            try:
                size = os.path.getsize(c.path)
            except OSError:
                size = 0
        if size > 0:
            sig.add((Path(c.path).name.casefold(), size))
    return sig


# Two DCIM cards sharing this much of their (name, size) clip set are the same
# card offloaded twice, whatever their dates say.
_DUPLICATE_OFFLOAD_OVERLAP = 0.5


def _dcim_offloads_on_distinct_dates(group: List[CardInfo]) -> bool:
    """True when every card in a same-identity group is DCIM-style and each has
    its own EXPLICIT shoot date (user override, clip-filename date or dated
    ancestor folder; never file mtimes): their destinations land in different
    date folders, so they are distinct days, not duplicate offloads.
    Any same date, unknown/mtime-only date, cinema-style card, or two cards
    sharing identical clips (same names and sizes) keeps the block."""
    if len(group) < 2 or not all(_is_dcim_style_card(c) for c in group):
        return False
    dates = []
    for c in group:
        if getattr(c, "date_override_error", None):
            return False
        d = getattr(c, "date_override", None)
        if not d:
            _auto, clip_date, ancestor_date = _select_card_date(c, Path(c.card_folder))
            d = clip_date or ancestor_date
        if not d:
            return False
        dates.append(d)
    if len(set(dates)) != len(dates):
        return False
    sigs = [_card_clip_signature(c) for c in group]
    for i in range(len(sigs)):
        for j in range(i + 1, len(sigs)):
            a, b = sigs[i], sigs[j]
            if a and b and len(a & b) >= _DUPLICATE_OFFLOAD_OVERLAP * min(len(a), len(b)):
                return False
    return True


def _paths_same(a, b) -> bool:
    """True when a and b name the same folder: os.path.samefile when both
    exist, else their resolved paths (casefolded on macOS / Windows, whose
    volumes are case-insensitive by default). /tmp/x and /private/tmp/x are
    the same."""
    try:
        if os.path.exists(a) and os.path.exists(b):
            return os.path.samefile(a, b)
    except OSError:
        pass
    return _resolved_key(a) == _resolved_key(b)


def _resolved_key(p) -> str:
    """Comparable key for a path: resolved, normcased, casefolded where the
    filesystem is case-insensitive by default."""
    try:
        text = str(Path(p).resolve())
    except (OSError, RuntimeError):
        text = os.path.abspath(str(p))
    text = os.path.normcase(os.path.normpath(text))
    if sys.platform in ("darwin", "win32") or os.name == "nt":
        text = text.casefold()
    return text


def _engulfing_cards(cards: List[CardInfo], skip_ids) -> Dict[int, CardInfo]:
    """{id(card): an inner card} for each card whose folder strictly CONTAINS
    another card's folder: moving it would silently carry that card along.
    Cards in skip_ids (unidentified riders) don't count either way."""
    resolved = {id(c): Path(_resolved_key(c.card_folder)) for c in cards}
    out: Dict[int, CardInfo] = {}
    for c in cards:
        if id(c) in skip_ids:
            continue
        cp = resolved[id(c)]
        for o in cards:
            if o is c or id(o) in skip_ids:
                continue
            op_ = resolved[id(o)]
            if op_ != cp and op_.is_relative_to(cp):
                out[id(c)] = o
                break
    return out


def build_reorganize_plan(
    input_path: str,
    cards: List[CardInfo],
    job_name: Optional[str] = None,
    assignments=None,
    folder_template: Optional[str] = "standard",
) -> ReorgPlan:
    """
    Build a reorganization plan from scan results.
    Does NOT move anything — just computes source → destination mappings.

    `folder_template` picks the destination layout (FOLDER_TEMPLATES);
    "standard" is the long-standing {job}/{date}/{media}/{camera}/{card}.
    An unknown name raises ValueError before anything is computed.

    Assignment entries may also carry `date` ("YYYYMMDD" / "YYYY-MM-DD") to
    override a card's shoot date, and `camera_label` renames ANY card (not
    only review ones). Both also apply to audio/photo folders, keyed by the
    folder's source path as shown in the plan. An invalid date blocks that
    card instead of filing it under a date the user didn't choose.

    `assignments` (Phase 5): optional user camera assignments keyed by card
    source folder path (see apply_card_assignments). Applied to the cards
    BEFORE any routing or collision check, so an assigned card becomes a normal
    executable move — and any NEW collision an assignment introduces is still
    caught by the offload-identity / duplicate-destination nets below
    (idempotent, fail-safe).
    """
    # Apply user camera assignments first. This clears needs_review on assigned
    # cards and sanitizes their labels, so the gates/collisions below see the
    # post-assignment state (an assignment can both RESOLVE one card's review
    # and CREATE a fresh duplicate-destination collision — both handled below).
    folder_template = validate_folder_template(folder_template)
    # Always called: with no assignments it restores every card's detected
    # identity, so a label/date withdrawn since the last plan is gone.
    apply_card_assignments(cards, assignments)
    # Audio/photo folders aren't CardInfo objects; their label/date overrides
    # are looked up by source path when their moves are planned.
    folder_overrides = _normalize_assignments(assignments)

    input_dir = Path(input_path).resolve()

    if not job_name:
        job_name = detect_job_name(input_path)
    # One safe path component, never a traversal or nested path (M6).
    job_name = sanitize_job_name(job_name)
    if folder_template != "date_only" and \
            (input_dir / job_name).resolve().parent != input_dir:
        raise ValueError(f"Job name {job_name!r} isn't a single folder name")

    # If the input folder IS the job folder (name matches the detected job
    # name), don't nest — use input_dir as the root.  This handles template-
    # structured drives where the scan target is already the job folder.
    input_job = _extract_job_name_from_string(input_dir.name)
    if folder_template == "date_only":
        root = input_dir   # no job wrapper: dates sit directly in the scan folder
    elif input_dir.name == job_name or (input_job and input_job == job_name):
        root = input_dir
    else:
        root = input_dir / job_name

    plan = ReorgPlan(
        job_name=job_name,
        root_path=str(root),
        scan_path=str(input_dir),
    )

    # Plan-scoped file-count memo (finding #71): a folder reached by both a card
    # move and the audio/photo finders is walked once, not repeatedly. Fresh per
    # build so it never goes stale across reorganize runs.
    count_cache: Dict[str, int] = {}

    # Offload-identity collisions (findings #23 #36 #70): cards that share the
    # same (camera_type, card_id) from different folders are separate offloads
    # of the SAME logical card. Even when our DIT-name cleaner keeps their
    # folder names distinct (so no destination collides), routing both
    # automatically risks merging/confusing two distinct media sets. Per the
    # fail-safe principle we BLOCK these and surface them for user
    # disambiguation rather than guess-and-move.
    # Companion moves (a card's _Reports / in-camera proxy folders) → the index
    # of the card's own move, so a companion is never moved away from a card
    # whose move ends up blocked by the duplicate-destination net below.
    companion_of: Dict[int, int] = {}
    proxy_companion_sources: List[str] = []
    proxy_folder_cache: Dict[str, Optional[frozenset]] = {}

    # Catch-all unidentified cards nested in another card ride along with it;
    # ones whose folder contains other cards are blocked (see helper).
    unid_riders, unid_ancestors = _unidentified_card_layout(cards)
    # A (non-unidentified) card whose folder contains another card's folder
    # would move that card with it: blocked instead (see the video loop).
    engulfing = _engulfing_cards(cards, set(unid_riders) | set(unid_ancestors))
    # Destinations of folders already in their organized place: a new move
    # onto one of them is blocked in the collision pass (it would fail
    # mid-execute, or merge into the organized folder).
    occupied_dests: Dict[str, str] = {}

    _identity_groups: Dict[Tuple[str, str], int] = defaultdict(int)
    _identity_members: Dict[Tuple[str, str], List[CardInfo]] = defaultdict(list)
    for _c in cards:
        if not getattr(_c, "needs_review", False) and id(_c) not in unid_riders:
            _identity_groups[(_c.camera_type, _c.card_id)] += 1
            _identity_members[(_c.camera_type, _c.card_id)].append(_c)
    # DCIM cards that share only a generic DCIM folder name (100CANON,
    # 118NZ7_2...) but were shot on different days route normally; a true
    # destination collision is still caught by the duplicate-destination net.
    for _key, _members in _identity_members.items():
        if _identity_groups[_key] > 1 and _dcim_offloads_on_distinct_dates(_members):
            _identity_groups[_key] = 1

    # --- Video cards ---
    for card in cards:
        card_path = Path(card.card_folder)

        if id(card) in unid_riders:
            host = unid_riders[id(card)]
            plan.warnings.append(
                f"{card.clip_count} unidentified clip(s) in '{card_path.name}' "
                f"sit inside card '{host.card_id}' ({host.camera_label}) and "
                f"move only with that card's folder.")
            continue

        if id(card) in unid_ancestors:
            plan.blocked.append({
                "source": str(card_path),
                "destination": "",
                "media_type": "video",
                "camera_model": card.camera_label or card.camera_type,
                "reel": card.card_id,
                "date": "",
                "reason": "unidentified-video: folder also contains other "
                          "camera cards (move them apart first)",
            })
            plan.warnings.append(
                f"BLOCKED: unidentified video in '{card_path.name}' shares its "
                f"folder tree with other camera cards — it will not be moved.")
            continue

        if id(card) in engulfing:
            inner = engulfing[id(card)]
            plan.blocked.append({
                "source": str(card_path),
                "destination": "",
                "media_type": "video",
                "camera_model": card.camera_label or card.camera_type,
                "reel": card.card_id,
                "date": "",
                "reason": (f"contains-other-card: folder also holds card "
                           f"'{inner.card_id}' ({inner.camera_label or inner.camera_type}) "
                           f"at '{inner.card_folder}' (move them apart first)"),
            })
            plan.warnings.append(
                f"BLOCKED: card '{card.card_id}' folder '{card_path.name}' contains "
                f"another card ('{inner.card_id}') — moving it would carry that "
                f"card along, so it will not be moved.")
            continue

        # SAFETY GATE (Phase 0 — findings #1 #15 #16 #17 #23 #31): never emit an
        # executable video move for a card the engine is not confident about.
        # Collect it for user review instead of moving irreplaceable media.
        if getattr(card, "needs_review", False):
            plan.needs_review.append(_make_review_item(card))
            plan.warnings.append(
                f"Card '{card.card_id}' ({card.camera_type}) needs review "
                f"before it can be reorganized: {card.review_reason}"
            )
            continue

        # SAFETY GATE (findings #23 #36 #70): multiple offloads of the same
        # card identity → block both for disambiguation. Never silently move
        # two distinct offloads of one reel.
        #
        # An explicit user assignment with confirm=True overrides this block:
        # the user has acknowledged the two offloads and accepted routing them.
        # They still get distinct on-disk destinations via _get_clean_card_name,
        # and any TRUE destination collision is still caught by the
        # duplicate-destination net below — so confirming identity here cannot
        # silently merge two folders onto one path.
        if (_identity_groups.get((card.camera_type, card.card_id), 0) > 1
                and not getattr(card, "assignment_confirmed", False)):
            plan.blocked.append({
                "source": str(card_path),
                "destination": "",
                "media_type": "video",
                "camera_model": card.camera_label or card.camera_type,
                "reel": card.card_id,
                "date": "",
                "reason": "offload-collision (multiple offloads of the same "
                          "card identity — requires disambiguation)",
            })
            plan.warnings.append(
                f"BLOCKED offload collision: multiple '{card.card_id}' "
                f"({card.camera_type}) cards from different folders "
                f"(e.g. '{card_path.name}'). These appear to be separate "
                f"offloads of the same card and must be disambiguated before "
                f"reorganizing — none will be moved."
            )
            continue

        # Reel: always use the card ID from the camera's own metadata.
        # DIT folder names (e.g., "B001_...") can contradict the camera's
        # actual unit designation (e.g., CanonA_0003 → card A, not B).
        # The card ID is authoritative because it comes from the camera itself.
        reel = card.card_id

        # Shoot date, computed ONCE here and reused for BOTH the video move
        # and the card's report move so they never split across different
        # /YYYYMMDD/ folders (finding #39). See _select_card_date.
        date, clip_date, ancestor_date = _select_card_date(card, card_path,
                                                           scan_root=input_dir)
        clock_reset = False
        clock_reset_warning = None   # (date_warnings entry, warnings line)

        # Camera clock-reset check: a clip-filename date far from the dated
        # shoot-day folder the card sits in (Venice 2 cards stamped 220101
        # inside 20261028/) is surfaced with the folder date as a suggestion.
        # The clip date still wins unless the user sets a date override.
        if (clip_date and ancestor_date and not getattr(card, "date_override", None)
                and not getattr(card, "date_override_error", None)):
            gap = _date_gap_days(clip_date, ancestor_date)
            if gap is not None and gap > _CLOCK_RESET_THRESHOLD_DAYS:
                clock_reset = True

                def _fmt(d):
                    return f"{d[:4]}-{d[4:6]}-{d[6:]}"
                clock_reset_warning = ({
                    "source": card.card_folder,
                    "card_id": card.card_id,
                    "camera_label": card.camera_label,
                    "detected_date": clip_date,
                    "suggested_date": ancestor_date,
                    "reason": (f"Camera clock may be reset ({_fmt(clip_date)}) "
                               f"— folder date is {_fmt(ancestor_date)}"),
                }, (
                    f"Card '{card.card_id}' ({card.camera_label}): clip dates "
                    f"say {_fmt(clip_date)} but it sits in a {_fmt(ancestor_date)} "
                    f"folder — camera clock may be reset. Set the date to "
                    f"{_fmt(ancestor_date)} if that is the shoot day."))

        if getattr(card, "date_override_error", None):
            plan.blocked.append({
                "source": str(card_path),
                "destination": "",
                "media_type": "video",
                "camera_model": card.camera_label or card.camera_type,
                "reel": reel,
                "date": "",
                "reason": f"invalid-date-override: {card.date_override_error}",
            })
            plan.warnings.append(
                f"BLOCKED card '{card.card_id}': {card.date_override_error}")
            continue
        if getattr(card, "date_override", None):
            date = card.date_override   # user's choice wins (already validated)

        if not date:
            date = "Unknown_Date"
            plan.warnings.append(
                f"Could not determine date for card {card.card_id} "
                f"({card.camera_type}). Using '{date}'."
            )

        # Sanitize the model label before it becomes a path component
        # (findings #6 #7 #16 #60). The raw label can carry header/metadata
        # garbage, separators, or '..'. Fall back to the ecosystem type.
        raw_model = card.camera_label or card.camera_type
        camera_model = sanitize_label(raw_model, fallback=sanitize_label(card.camera_type, "Unknown"))

        # Strip DIT-appended metadata from the card folder name.
        # DITs often append job name, date, etc. when offloading, e.g.
        # "C001_emo_ado_5950_spotlights_20251204" → "C001R3HC".
        # The camera's own card label (e.g. "C001R3HC", "CanonA001") must
        # be preserved — only job/date metadata should be stripped.
        # NOTE: folder_name is a real on-disk name we are preserving, so it is
        # NOT passed through sanitize_label — only the derived model component is.
        folder_name = _get_clean_card_name(card_path, reel, camera_model)

        # A clock-reset card that ALREADY sits in its organized place under
        # the folder date (a re-run after the user filed it there) stays put:
        # never propose moving it back out to the bogus camera date.
        if (clock_reset and date == clip_date and ancestor_date
                and not getattr(card, "date_override", None)):
            folder_dated = (_template_dir(root, folder_template, "Videos",
                                          camera_model, ancestor_date) / folder_name)
            if _paths_same(card_path, folder_dated):
                date = ancestor_date

        camera_dir = _template_dir(root, folder_template, "Videos", camera_model, date)
        dest = camera_dir / folder_name

        # Already where it belongs (a re-run on an organized tree): nothing to
        # move. Counted so the UI can say "N already organized" instead of
        # reporting it as a self-nested block. Companions still get checked.
        # _paths_same: /tmp/... and /private/tmp/... are one place.
        card_in_place = _paths_same(card_path, dest)
        if card_in_place:
            plan.already_organized_count += 1
            occupied_dests[_resolved_key(dest)] = str(card_path)

        # Clock-reset advisory, unless the card is already filed under its
        # folder date (a clean re-run on an organized tree says nothing).
        if clock_reset_warning is not None and not (
                card_in_place and date == ancestor_date):
            plan.date_warnings.append(clock_reset_warning[0])
            plan.warnings.append(clock_reset_warning[1])

        # SAFETY GATE (finding #67): never plan a move whose destination is
        # nested inside the source (or vice versa). This happens when the scanned
        # input IS a single flat card folder and anti-nesting sets root ==
        # input_dir == card_path, making dest = card_path/date/Videos/... — an
        # os.rename of a folder into its own subtree fails with EINVAL mid-run
        # and pollutes the card with empty scaffold dirs. Block it for the user.
        if not card_in_place and _is_self_nested_move(card_path, dest):
            plan.blocked.append({
                "source": str(card_path),
                "destination": str(dest),
                "media_type": "video",
                "camera_model": camera_model,
                "reel": reel,
                "date": date,
                "reason": "self-nested move (destination is inside the source "
                          "folder — scan target appears to be a single card; "
                          "choose a parent folder as the input instead)",
            })
            plan.warnings.append(
                f"BLOCKED self-nested move: card '{card.card_id}' "
                f"({card.camera_type}) would be moved into its own subtree "
                f"('{dest}'). Point the app at the card's PARENT folder to "
                f"reorganize it."
            )
            continue

        card_move_idx: Optional[int] = None
        if not card_in_place:
            card_move_idx = len(plan.moves)
            plan.moves.append(ReorgMove(
                source=str(card_path),
                destination=str(dest),
                media_type="video",
                camera_model=camera_model,
                reel=reel,
                date=date,
                file_count=_count_files_in_tree(str(card_path), count_cache),
            ))

        def _add_companion(source: Path, destination: Path) -> None:
            if _paths_same(source, destination):
                occupied_dests[_resolved_key(destination)] = str(source)
                return  # already beside its card in the organized tree
            if card_move_idx is not None:
                companion_of[len(plan.moves)] = card_move_idx
            plan.moves.append(ReorgMove(
                source=str(source),
                destination=str(destination),
                media_type="video",
                camera_model=camera_model,
                reel=reel,
                date=date,
                file_count=_count_files_in_tree(str(source), count_cache),
            ))

        # Look for associated report folders (ShotPut, Silverstack, etc.)
        # Only move the card-level report (sibling of the card folder itself).
        # Wrapper-level reports (e.g., B001_jobname_date_Reports) are left in
        # place — they belong to the DIT's offload job, not the camera card.
        reports_folder = card_path.parent / f"{card_path.name}_Reports"
        if reports_folder.is_dir():
            # Rename report folder to match the cleaned card name
            _add_companion(reports_folder, camera_dir / f"{folder_name}_Reports")

        # In-camera proxies offloaded beside the card (e.g. the proxy SD card
        # of a C400 in `CanonF_0001_InCamProxy`) ride along into the same
        # camera folder. The DIT's suffix is kept on the cleaned card name;
        # a generic name ("Proxy") becomes `{card}_InCamProxy`. Never
        # `{card}_Proxy` — that is the app's own render-output convention.
        for pf in _in_camera_proxy_companions(card, card_path, input_dir,
                                              proxy_folder_cache):
            if pf.name.startswith(card_path.name):
                pf_name = folder_name + pf.name[len(card_path.name):]
            else:
                pf_name = f"{folder_name}_InCamProxy"
            proxy_companion_sources.append(str(pf))
            _add_companion(pf, camera_dir / pf_name)

    # --- Unclassified-media safety net (finding #15) ---
    # Folders holding video / unknown media that no detected card covers must be
    # kept out of the audio & photo walk-ups (so a stray companion file can't
    # drag the unrecognized video into Audio/ or Photos/) and surfaced as
    # blocked. They are added to the exclude set below alongside the video cards.
    #
    # A confirmed assignment (confirm=True) on such a folder is an explicit user
    # override of this content-hazard block: those folders are dropped from the
    # net so they are no longer surfaced as blocked. (Routing them as movable
    # media would require an actual detected card; the override here simply stops
    # re-flagging a folder the user has explicitly acknowledged.)
    _confirmed_sources = {
        os.path.normpath(str(c.card_folder))
        for c in cards if getattr(c, "assignment_confirmed", False)
    }
    video_card_paths = [str(Path(c.card_folder)) for c in cards]
    # One directory walk shared by the unclassified / audio / photo finders.
    walk_entries = _walk_pruned_common(input_path)
    unclassified = [
        (uf, reason)
        for uf, reason in _find_unclassified_media_folders(
            input_path, video_card_paths, walk_entries=walk_entries)
        if os.path.normpath(uf) not in _confirmed_sources
    ]
    for uf, reason in unclassified:
        plan.blocked.append({
            "source": uf,
            "destination": "",
            "media_type": "unknown",
            "camera_model": "",
            "reel": Path(uf).name,
            "date": "",
            "reason": reason,
        })
        plan.warnings.append(
            f"Unclassified media in '{Path(uf).name}' was not moved "
            f"({reason}). Review manually."
        )

    walkup_exclude = (video_card_paths + proxy_companion_sources
                      + [uf for uf, _r in unclassified])

    # --- Audio folders (exclude video card + unclassified media paths) ---
    # blocked_out collects audio folders whose subtree is not pure audio
    # (findings #11 #15) — those are appended to plan.blocked, never moved.
    audio_blocked: List[dict] = []
    audio_folders = _find_audio_folders(
        input_path, exclude_paths=walkup_exclude, blocked_out=audio_blocked,
        count_cache=count_cache, walk_entries=walk_entries,
    )
    for ab in audio_blocked:
        plan.blocked.append(ab)
        plan.warnings.append(
            f"Audio folder '{ab['reel']}' was not moved ({ab['reason']}). "
            f"Review manually."
        )

    # MP3-only folders from a recorder's second SD card won't have recorder
    # clues in their path. Match each MP3 companion to a SPECIFIC recorder by
    # comparing basename stems / reel numbers to that recorder's WAV stems —
    # NOT by date alone (findings #13 #42). When the date has multiple recorders
    # and stems don't disambiguate, the companion is left as Unknown_Recorder
    # with a warning rather than being silently attributed to the first.
    #
    # First pass: index known recorders by date with their WAV/BWF stems.
    #   date → list of (recorder_model, set_of_stems)
    known_by_date: Dict[str, List[Tuple[str, set]]] = defaultdict(list)
    for af in audio_folders:
        if af["recorder_model"] != "Unknown_Recorder" and af["date"]:
            known_by_date[af["date"]].append(
                (af["recorder_model"], _audio_stems_in_tree(af["path"],
                                                            {'.wav', '.bwf'}))
            )

    def _adjacent_days(d: str) -> List[str]:
        try:
            day = _parse_yyyymmdd(d)
        except ValueError:
            return []
        return [(day + timedelta(days=k)).strftime('%Y%m%d') for k in (-1, 1)]

    # Second pass: resolve all-MP3 unknown companion folders.
    for af in audio_folders:
        if af["recorder_model"] != "Unknown_Recorder" or not af["date"]:
            continue
        # A recorder clock that rolls past midnight between the WAV and MP3
        # cards puts them on adjacent dates (finding #30): recorders from the
        # day before/after are considered too, but ONLY on clip-stem overlap
        # (never on "the only recorder that day").
        near_days = [d for d in _adjacent_days(af["date"]) if d in known_by_date]
        if af["date"] not in known_by_date and not near_days:
            continue
        all_mp3 = all(
            os.path.splitext(f)[1].lower() == '.mp3'
            for root, _, files in os.walk(af["path"])
            for f in files if not f.startswith('.')
        )
        if not all_mp3:
            continue

        recorders_today = known_by_date.get(af["date"], [])
        mp3_stems = _audio_stems_in_tree(af["path"], {'.mp3'})

        # Score each recorder by stem overlap with the MP3 companion.
        matches = [
            (model, len(mp3_stems & stems))
            for (model, stems) in recorders_today
        ]
        positive = [(model, n) for (model, n) in matches if n > 0]

        if not positive and near_days:
            near_positive = [
                (model, d) for d in near_days
                for (model, stems) in known_by_date[d]
                if mp3_stems & stems
            ]
            if len(near_positive) == 1:
                model, d = near_positive[0]
                log.info("MP3 companion '%s' (%s) matched %s on adjacent date %s "
                         "by clip stems (clock drift across midnight).",
                         Path(af["path"]).name, af["date"], model, d)
                af["recorder_model"] = model
                af["is_mp3_card"] = True
                af["date"] = d   # file the mirror beside its WAV card
                continue
            if not recorders_today:
                if near_positive:
                    af["is_mp3_card"] = True
                    plan.warnings.append(
                        f"MP3 companion '{Path(af['path']).name}' matches more "
                        f"than one recorder on adjacent dates. Filed under "
                        f"Unknown_Recorder — review manually.")
                continue

        if len(positive) == 1:
            # Exactly one recorder's WAV stems overlap → confident match.
            af["recorder_model"] = positive[0][0]
            af["is_mp3_card"] = True
        elif not positive and len(recorders_today) == 1:
            # No stem overlap, but only ONE recorder on this date → the
            # date alone is unambiguous; safe to attribute.
            af["recorder_model"] = recorders_today[0][0]
            af["is_mp3_card"] = True
        else:
            # 2+ recorders share the date and stems don't disambiguate (no
            # overlap, or a tie). Do NOT guess — leave as Unknown_Recorder MP3
            # and warn for review (findings #13 #42).
            af["is_mp3_card"] = True
            log.info(
                "MP3 companion '%s' on %s could not be matched to a specific "
                "recorder (%d recorders share the date, stems ambiguous); "
                "leaving as Unknown_Recorder MP3.",
                Path(af["path"]).name, af["date"], len(recorders_today),
            )
            plan.warnings.append(
                f"MP3 companion '{Path(af['path']).name}' could not be matched "
                f"to a specific recorder ({len(recorders_today)} recorders on "
                f"{af['date']}). Filed under Unknown_Recorder — review manually."
            )

    for af in audio_folders:
        override = folder_overrides.get(os.path.normpath(af["path"]), {})
        if not _apply_folder_override(af, override, "recorder_model", "audio", plan):
            continue
        date = af["date"] or "Unknown_Date"
        if not af["date"]:
            plan.warnings.append(
                f"Could not determine date for audio folder "
                f"'{Path(af['path']).name}'. Using '{date}'."
            )

        audio_path = Path(af["path"])
        # Sanitize the recorder model before it becomes a path component
        # (findings #6 #7 #60). Derived from header/path heuristics.
        recorder_model = sanitize_label(af["recorder_model"], fallback="Unknown_Recorder")
        audio_dir = _template_dir(root, folder_template, "Audio", recorder_model, date)
        # MP3 companion cards get a descriptive folder name instead of
        # the original (often just a date like "2026_03_31")
        if af["is_mp3_card"]:
            dest_name = f"{recorder_model} MP3"
            reel = dest_name
        else:
            dest_name = audio_path.name
            reel = af["reel"]
        dest = audio_dir / dest_name

        # Already in its organized spot (re-run): counted, not moved.
        if _paths_same(af["path"], dest):
            plan.already_organized_count += 1
            occupied_dests[_resolved_key(dest)] = af["path"]
        elif _is_self_nested_move(audio_path, dest):
            plan.blocked.append({
                "source": af["path"],
                "destination": str(dest),
                "media_type": "audio",
                "camera_model": recorder_model,
                "reel": reel,
                "date": date,
                "reason": "self-nested move (destination is inside the source "
                          "folder; choose a parent folder as the input instead)",
            })
            plan.warnings.append(
                f"Audio folder '{audio_path.name}' was not moved (destination "
                f"is inside it). Review manually.")
            continue
        else:
            plan.moves.append(ReorgMove(
                source=af["path"],
                destination=str(dest),
                media_type="audio",
                camera_model=recorder_model,
                reel=reel,
                date=date,
                file_count=af["file_count"],
            ))

        # Audio report folders — sibling of the audio card folder only
        reports_folder = audio_path.parent / f"{audio_path.name}_Reports"
        report_dest = audio_dir / reports_folder.name
        if reports_folder.is_dir() and _paths_same(reports_folder, report_dest):
            occupied_dests[_resolved_key(report_dest)] = str(reports_folder)
        elif reports_folder.is_dir():
            plan.moves.append(ReorgMove(
                source=str(reports_folder),
                destination=str(report_dest),
                media_type="audio",
                camera_model=recorder_model,
                reel=af["reel"],
                date=date,
                file_count=_count_files_in_tree(str(reports_folder), count_cache),
            ))

    # --- Photo folders ---
    # photo_blocked collects photo card roots whose subtree is not pure photo
    # (findings #12 #14 #15) — appended to plan.blocked, never moved.
    photo_blocked: List[dict] = []
    photo_folders = _find_photo_folders(
        input_path, exclude_paths=walkup_exclude, blocked_out=photo_blocked,
        count_cache=count_cache,
        video_card_paths=video_card_paths + proxy_companion_sources,
        walk_entries=walk_entries,
    )
    for pb in photo_blocked:
        plan.blocked.append(pb)
        plan.warnings.append(
            f"Photo folder '{pb['reel']}' was not moved ({pb['reason']}). "
            f"Review manually."
        )
    for pf_info in photo_folders:
        override = folder_overrides.get(os.path.normpath(pf_info["path"]), {})
        if not _apply_folder_override(pf_info, override, "camera_model", "photo", plan):
            continue
        date = pf_info["date"] or "Unknown_Date"
        photo_path = Path(pf_info["path"])
        # Sanitize the photo camera model before it becomes a path component
        # (findings #6 #7 #60).
        camera_model = sanitize_label(pf_info.get("camera_model", "Unknown"), fallback="Unknown")
        photo_dir = _template_dir(root, folder_template, "Photos", camera_model, date)
        dest = photo_dir / photo_path.name

        if _paths_same(pf_info["path"], dest):
            plan.already_organized_count += 1
            occupied_dests[_resolved_key(dest)] = pf_info["path"]
            continue
        # Same gate as video cards (finding #67): never rename a folder
        # into its own subtree.
        if _is_self_nested_move(photo_path, dest):
            plan.blocked.append({
                "source": pf_info["path"],
                "destination": str(dest),
                "media_type": "photo",
                "camera_model": camera_model,
                "reel": photo_path.name,
                "date": date,
                "reason": "self-nested move (destination is inside the source "
                          "folder; choose a parent folder as the input instead)",
            })
            plan.warnings.append(
                f"Photo folder '{photo_path.name}' was not moved (destination "
                f"is inside it). Review manually.")
            continue
        plan.moves.append(ReorgMove(
            source=pf_info["path"],
            destination=str(dest),
            media_type="photo",
            camera_model=camera_model,
            reel=photo_path.name,
            date=date,
            file_count=pf_info["file_count"],
        ))

    # --- Validate no duplicate destinations ---
    # Collision keys are normalized with os.path.normcase so case-only variants
    # collide on case-insensitive macOS volumes (finding #20). For a
    # "duplicate_card" (or "cross_type") collision we do NOT auto-suffix and
    # proceed — that risks merging/misrouting two distinct cards (finding #23).
    # Instead we BLOCK both colliding moves (exclude from executable moves) and
    # surface them for user disambiguation. Auto-suffix is reserved for the
    # harmless "duplicate_report" case.
    def _dest_key(dest: str) -> str:
        # normcase handles Windows; on POSIX it is a no-op, so casefold() is
        # added to catch case-only collisions on case-insensitive macOS volumes
        # (finding #20). macOS APFS/HFS+ are case-insensitive by default, so two
        # destinations differing only in case ARE the same directory on disk.
        return os.path.normcase(os.path.normpath(dest)).casefold()

    seen_dests: Dict[str, int] = {}  # normalized dest → index of first claimer
    blocked_indices: set = set()
    occupied_reason: Dict[int, str] = {}
    for i, move in enumerate(plan.moves):
        occupant = occupied_dests.get(_resolved_key(move.destination))
        if occupant is not None and not _paths_same(occupant, move.source):
            # The destination is a folder already filed there (re-run on an
            # organized tree): refuse in the plan, not mid-execute.
            blocked_indices.add(i)
            occupied_reason[i] = (f"destination-occupied: '{Path(occupant).name}' is "
                                  "already organized at that destination "
                                  "(requires disambiguation)")
            plan.warnings.append(
                f"BLOCKED: '{Path(move.source).name}' targets '{move.destination}', "
                f"where an already-organized folder sits — it will not be moved.")
            continue
        key = _dest_key(move.destination)
        if key in seen_dests:
            first_idx = seen_dests[key]
            first_move = plan.moves[first_idx]
            if move.media_type != first_move.media_type:
                conflict_type = "cross_type"
            elif "_Reports" in Path(move.source).name or "_Reports" in Path(first_move.source).name:
                conflict_type = "duplicate_report"
            else:
                conflict_type = "duplicate_card"

            plan.conflicts.append(ReorgConflict(
                move_indices=[first_idx, i],
                destination=move.destination,
                conflict_type=conflict_type,
            ))

            if conflict_type == "duplicate_report":
                # Harmless: auto-suffix the later report folder to avoid the
                # collision and let it proceed.
                base_dest = move.destination
                counter = 2
                while _dest_key(move.destination) in seen_dests:
                    move.destination = f"{base_dest}_{counter}"
                    counter += 1
                plan.warnings.append(
                    f"Report destination conflict: '{Path(move.source).name}' "
                    f"renamed to '{Path(move.destination).name}' to avoid collision."
                )
                seen_dests[_dest_key(move.destination)] = i
            else:
                # duplicate_card / cross_type: refuse to execute either move.
                blocked_indices.add(first_idx)
                blocked_indices.add(i)
                plan.warnings.append(
                    f"BLOCKED destination collision ({conflict_type}): "
                    f"'{Path(first_move.source).name}' and "
                    f"'{Path(move.source).name}' both target "
                    f"'{move.destination}'. These must be disambiguated before "
                    f"reorganizing — neither will be moved."
                )
        else:
            seen_dests[key] = i

    # A companion (report / in-camera proxy folder) whose card move is blocked
    # stays with the card: block it too rather than move it away on its own.
    for comp_idx, card_idx in companion_of.items():
        if card_idx in blocked_indices:
            blocked_indices.add(comp_idx)

    # Record blocked moves and exclude them from the executable plan so
    # execute_reorganize can never move a collided/needs-review card.
    if blocked_indices:
        for idx in sorted(blocked_indices):
            m = plan.moves[idx]
            plan.blocked.append({
                "source": m.source,
                "destination": m.destination,
                "media_type": m.media_type,
                "camera_model": m.camera_model,
                "reel": m.reel,
                "date": m.date,
                "reason": occupied_reason.get(
                    idx, "duplicate-destination collision (requires disambiguation)"),
            })
        plan.moves = [m for j, m in enumerate(plan.moves) if j not in blocked_indices]

    _warn_stranded_proxy_folders(plan, cards, input_dir)
    return plan


def _warn_stranded_proxy_folders(plan: ReorgPlan, cards: List[CardInfo],
                                 scan_root: Path) -> None:
    """M2: a video card moved after its proxies were rendered leaves its
    sibling `_Proxy` folder behind (moving proxy folders across a changed
    layout is not done automatically). Say so, once per folder, never
    silently."""
    moved = {_resolved_key(m.source) for m in plan.moves if m.media_type == "video"}
    if not moved:
        return
    seen = set()
    for card in cards:
        if _resolved_key(card.card_folder) not in moved:
            continue
        # Compute the SIBLING base directly: card.proxy_subfolder may be a
        # stale custom_root assignment, so it can't name the sibling subfolder.
        try:
            base = _proxy_base_dir(
                _find_camera_type_folder(card, str(scan_root)), "sibling", "",
                _proxy_base_name_for(card.camera_label, card.clips))
        except Exception:
            continue
        if base is None:
            continue
        candidates = [base]
        # Per-card collision subfolders beside the flat folder: only ones
        # holding proxies named after THIS card's clips are its own.
        own_stems = _card_proxy_stems(card.clips)
        try:
            subdirs = sorted(p for p in base.iterdir()
                             if p.is_dir() and not p.name.startswith("."))
        except OSError:
            subdirs = []
        for sub in subdirs:
            stems = {k.casefold() for k in _proxy_files_by_stem(sub)}
            if stems & own_stems:
                candidates.append(sub)
        for proxy_dir in candidates:
            key = _resolved_key(proxy_dir)
            if key in seen or not proxy_dir.is_dir():
                continue
            try:
                inside_moved = any(Path(key).is_relative_to(Path(m)) for m in moved)
            except ValueError:
                inside_moved = False
            if inside_moved:
                continue    # travels with its card
            if not _proxy_files_by_stem(proxy_dir):
                continue
            seen.add(key)
            plan.warnings.append(
                f"Existing proxy folder '{proxy_dir.name}' ({proxy_dir}) stays "
                f"where it is: card '{card.card_id}' ({card.camera_label}) moves "
                "without it. Move that folder beside the organized card, or "
                "re-render proxies after organizing.")
            break


def _apply_folder_override(info: dict, override: dict, model_key: str,
                           media_type: str, plan: "ReorgPlan") -> bool:
    """Apply a user label/date override to an audio/photo folder entry in
    place. Returns False (and records a blocked item) when the date is invalid,
    so the folder is left where it is."""
    if not override:
        return True
    raw_label = override.get("camera_label") or override.get("label")
    if raw_label:
        info[model_key] = sanitize_label(raw_label, fallback=info.get(model_key) or "Unknown")
    raw_date = override.get("date")
    if raw_date not in (None, ""):
        try:
            info["date"] = parse_date_override(raw_date)
        except ValueError as e:
            plan.blocked.append({
                "source": info["path"],
                "destination": "",
                "media_type": media_type,
                "camera_model": info.get(model_key, ""),
                "reel": Path(info["path"]).name,
                "date": "",
                "reason": f"invalid-date-override: {e}",
            })
            plan.warnings.append(f"BLOCKED '{Path(info['path']).name}': {e}")
            return False
    return True


def _is_self_nested_move(source, destination) -> bool:
    """True if a move would relocate ``source`` into its own subtree (or place
    the destination at/over the source) — finding #67.

    os.rename of a directory into a path nested under itself fails with EINVAL
    after the destination scaffold has already been created, leaving a broken
    partial reorg. Detect it from the path strings alone (no disk access) so the
    plan can refuse the move up front. Compares resolved paths so symlinks /
    '..' / trailing-slash variants don't slip past.
    """
    try:
        src = Path(source).resolve()
        dst = Path(destination).resolve()
    except OSError:
        return False
    if src == dst:
        return True
    # dest inside source, or source inside dest — either way os.rename breaks.
    return dst.is_relative_to(src) or src.is_relative_to(dst)


def _verify_same_filesystem(source: str, destination: str) -> bool:
    """Check that source and destination are on the same filesystem."""
    # Create the destination parent if needed to check the filesystem
    dest_check = Path(destination)
    while not dest_check.exists():
        dest_check = dest_check.parent
    return os.stat(source).st_dev == os.stat(str(dest_check)).st_dev


def _write_log_durable(log_path: str, log_data: dict) -> None:
    """Atomically write the reorganize log and force it to stable storage.

    A naive in-place rewrite can truncate the log if the process dies mid
    json.dump — leaving moved media with NO recoverable log. So we write to a
    temp file in the SAME directory, flush()+os.fsync() it, then os.replace()
    it over the real log (atomic rename on POSIX), then fsync the directory so
    the rename is durable. At every instant the on-disk _reorganize_log.json is
    either the previous complete version or the new complete version — never a
    truncated half-write (findings #21 #45).
    """
    tmp_path = log_path + ".tmp"
    with open(tmp_path, 'w') as f:
        json.dump(log_data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    # Atomic swap into place: a crash before this leaves the old log intact,
    # a crash after leaves the new log intact. There is no truncated window.
    os.replace(tmp_path, log_path)
    # fsync the directory so the rename (directory entry) is durable.
    try:
        dir_fd = os.open(os.path.dirname(log_path), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        # Some filesystems don't permit directory fsync; the file fsync above
        # plus the atomic replace are the important durability barriers.
        pass


def _remove_emptied_source_parents(sources: List[str], scan_root: Path,
                                   reorg_root: Path) -> List[str]:
    """Remove directories left empty by moving `sources` away: each source's
    ancestors strictly inside `scan_root` (never scan_root / reorg_root, nor
    anything inside reorg_root when it differs from scan_root), deepest
    first, only when nothing but .DS_Store remains. Returns removed paths."""
    # Resolved, so /var vs /private/var (or a symlinked volume path) can't
    # make a moved card's parent look outside the scan root.
    scan_root = Path(os.path.realpath(scan_root))
    reorg_root = Path(os.path.realpath(reorg_root))
    protect_reorg_tree = scan_root != reorg_root
    candidates = set()
    for src in sources:
        parent = Path(os.path.realpath(Path(src).parent))
        while True:
            try:
                inside = parent.is_relative_to(scan_root) and parent != scan_root
            except ValueError:
                inside = False
            if not inside or parent == reorg_root:
                break
            if protect_reorg_tree and parent.is_relative_to(reorg_root):
                break
            candidates.add(parent)
            parent = parent.parent
    removed: List[str] = []
    for d in sorted(candidates, key=lambda p: len(p.parts), reverse=True):
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        if any(name != '.DS_Store' for name in entries):
            continue
        try:
            for name in entries:
                os.remove(os.path.join(str(d), name))
            os.rmdir(str(d))
            removed.append(str(d))
        except OSError:
            pass
    return removed


def _prior_reorg_log(log_path: str) -> Tuple[List[dict], List[str]]:
    """(done moves, removed dirs) of an earlier reorganize recorded in
    `log_path` that hasn't been undone (M1): a second reorganize of the same
    folder keeps them in its log, so undo reverses BOTH runs (newest first).
    Unreadable / undone / v1 logs contribute nothing."""
    try:
        with open(log_path, "r") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return [], []
    if not isinstance(data, dict) or data.get("undone") \
            or data.get("version", 1) < 2:
        return [], []
    moves = [dict(m) for m in data.get("moves", []) or []
             if isinstance(m, dict) and m.get("status") in ("done", "moving")]
    dirs = [d for d in data.get("created_dirs", []) or [] if isinstance(d, str)]
    return moves, dirs


def execute_reorganize(
    plan: ReorgPlan,
    progress_callback: Optional[callable] = None,
    cancel_event=None,
) -> dict:
    """
    Execute a reorganization plan with a crash-safe transactional log.

    Durability/recovery contract (findings #21 #22 #40 #44 #45 #66 #72 #73 #75):
    1. Validate all moves; abort BEFORE any move if validation fails.
    2. Create each move's destination parent JUST BEFORE its rename (finding #72)
       — not all up-front — so a failed/cancelled move leaves no orphan dirs.
    3. Write the FULL planned move list (status="in_progress", every move
       "pending") and fsync it BEFORE the first os.rename.
    4. After EACH os.rename: mark that move "done" (or "failed"+error), rewrite
       + fsync the log.
    5. Re-check os.path.exists immediately before each os.rename (finding #75).
    6. Check cancel_event BETWEEN moves (never mid-rename); flush the durable
       log before honoring a cancel (finding #22).
    7. On completion set status="complete" and fsync.

    Returns dict with 'success', 'moves_completed', 'total_moves', 'errors',
    'log_path', and 'cancelled'.
    """

    errors = []

    # --- Validation (re-check exists; abort whole run if any fails) ---
    for move in plan.moves:
        if not os.path.isdir(move.source):
            errors.append(f"Source not found: {move.source}")
            continue
        # Defensive net for finding #67: build_reorganize_plan already blocks
        # self-nested moves, but never os.rename a folder into its own subtree
        # even if a plan reaches here some other way (it fails EINVAL mid-run).
        if _is_self_nested_move(move.source, move.destination):
            errors.append(
                f"Self-nested move refused (destination inside source): "
                f"{move.source} → {move.destination}"
            )
            continue
        if os.path.exists(move.destination):
            errors.append(f"Destination already exists: {move.destination}")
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
            "total_moves": len(plan.moves),
            "errors": errors,
            "log_path": None,
            "cancelled": False,
        }

    # NOTE (finding #72): destination parent directories are NOT all created
    # up-front. Doing so left empty scaffold dirs for moves that later failed or
    # were cancelled, which the anti-nesting cleanup then had to tear down. Each
    # move now creates only its OWN parent chain immediately before its rename
    # (see the move loop), so a never-attempted/failed move leaves no orphaned
    # destination dirs.

    # --- Build the durable log skeleton (all moves pending) ---
    log_path = os.path.join(plan.root_path, "_reorganize_log.json")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    # An earlier, not-undone reorganize of this folder stays in the log (M1).
    prior_moves, prior_created = _prior_reorg_log(log_path)
    if prior_moves:
        log.info(f"Keeping {len(prior_moves)} earlier move(s) from {log_path} "
                 "so undo can reverse both runs")

    move_records = [
        {
            "index": i,
            "src": move.source,
            "dest": move.destination,
            "kind": move.media_type,
            "status": "pending",
            "error": None,
            # Retained metadata (informational; not required for undo).
            "camera_model": move.camera_model,
            "reel": move.reel,
            "date": move.date,
        }
        for i, move in enumerate(plan.moves)
    ]

    log_data = {
        "version": REORG_LOG_VERSION,
        "status": "in_progress",
        "timestamp": datetime.now().isoformat(),
        "job_name": plan.job_name,
        "root_path": plan.root_path,
        "scan_path": plan.scan_path,
        # Earlier runs' moves first, so undo (which reverses in reverse log
        # order) undoes this run before the earlier one.
        "moves": prior_moves + move_records,
        "created_dirs": list(prior_created),
    }

    # Persist the full plan BEFORE the first move so an interrupted run is
    # always recoverable.
    try:
        _write_log_durable(log_path, log_data)
    except OSError as e:
        log.error(f"Failed to write initial reorganize log: {e}")
        # Without a durable log we must not move irreplaceable media.
        return {
            "success": False,
            "moves_completed": 0,
            "total_moves": len(plan.moves),
            "errors": [f"Could not write recovery log, aborting: {e}"],
            "log_path": None,
            "cancelled": False,
        }

    # --- Execute moves ---
    total = len(plan.moves)
    completed = 0
    cancelled = False
    for i, move in enumerate(plan.moves):
        # Honor cancel BETWEEN moves only (never mid-rename). The log is already
        # durable up to this point.
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break

        rec = move_records[i]

        # Mark "moving" and durably persist BEFORE the rename. This removes the
        # ambiguous window where a folder is physically at dest but the log
        # still says "pending": a crash mid-rename leaves status="moving", and
        # undo treats that as "needs inspection" rather than guessing (H2).
        rec["status"] = "moving"
        rec["timestamp"] = datetime.now().isoformat()
        log_data["timestamp"] = rec["timestamp"]
        try:
            _write_log_durable(log_path, log_data)
        except OSError as e:
            log.error(f"Failed to mark move {i} as moving: {e}")

        try:
            # Create this move's parent chain just-in-time (finding #72) so a
            # never-reached or failing move never leaves an orphaned empty dest.
            os.makedirs(os.path.dirname(move.destination), exist_ok=True)
            # TOCTOU guard: re-check the destination right before the rename.
            if os.path.exists(move.destination):
                raise OSError(f"Destination appeared before move: {move.destination}")
            os.rename(move.source, move.destination)
            rec["status"] = "done"
            rec["timestamp"] = datetime.now().isoformat()
            completed += 1
        except OSError as e:
            err_msg = f"Failed to move {move.source}: {e}"
            errors.append(err_msg)
            log.error(err_msg)
            rec["status"] = "failed"
            rec["error"] = str(e)
            # Don't abort — continue with remaining moves.

        # Durably record this move's outcome before proceeding.
        log_data["timestamp"] = datetime.now().isoformat()
        try:
            _write_log_durable(log_path, log_data)
        except OSError as e:
            log.error(f"Failed to update reorganize log after move {i}: {e}")

        if progress_callback and rec["status"] == "done":
            progress_callback({
                "step": i + 1,
                "total": total,
                "action": "moved",
                "source": os.path.basename(move.source),
                "destination": move.destination,
                "media_type": move.media_type,
            })

    # --- Clean up emptied directories (only when not cancelled) ---
    # Only the parent chains of sources that were ACTUALLY moved (H5): walk up
    # from each moved folder's old parent while strictly inside the scan root,
    # removing directories the move left empty (only .DS_Store). Folders that
    # were already empty (user template dirs like 04_Exports), and anything
    # inside untouched or blocked cards, are never swept. Track removals for
    # undo (it recreates them).
    cleaned_dirs = []
    if not cancelled:
        scan_root = Path(plan.scan_path) if plan.scan_path else Path(plan.root_path).parent
        cleaned_dirs = _remove_emptied_source_parents(
            [rec["src"] for rec in move_records if rec["status"] == "done"],
            scan_root, Path(plan.root_path))

    # --- Finalize the log ---
    log_data["created_dirs"] = prior_created + cleaned_dirs
    if cancelled:
        log_data["status"] = "cancelled"
    elif errors:
        log_data["status"] = "failed"
    else:
        log_data["status"] = "complete"
    log_data["timestamp"] = datetime.now().isoformat()
    try:
        _write_log_durable(log_path, log_data)
    except OSError as e:
        log.error(f"Failed to write final reorganize log: {e}")

    return {
        "success": (not cancelled) and len(errors) == 0,
        "moves_completed": completed,
        "total_moves": total,
        "errors": errors,
        "log_path": log_path,
        "cancelled": cancelled,
    }


def undo_reorganize(
    log_path: str,
    progress_callback: Optional[callable] = None,
    cancel_event=None,
) -> dict:
    """
    Undo a reorganization by reading its log and reversing completed moves.

    Runs from an in_progress / failed / complete / cancelled log
    (findings #44 #66 #73 #75):
      1. Recreate created_dirs that were removed (shallowest-first).
      2. Reverse only moves with status == "done", in REVERSE order.
      3. Before each reverse-move, if the original src path is now OCCUPIED,
         REFUSE that one and record it (never clobber).
      4. Remove the now-empty reorganized directory structure.

    Backward-compatible with the legacy v1 log shape
    (moves with action=="move", cleaned_dirs).

    `cancel_event` (a threading.Event) is checked BEFORE each reverse move,
    never mid-rename. A cancelled undo leaves the scaffolding in place and the
    log not marked undone, so it can be retried.

    Returns dict with 'success', 'cancelled', 'moves_completed', 'total_moves',
    'errors', 'skipped', 'log_path'.
    """
    if not os.path.isfile(log_path):
        return {
            "success": False,
            "cancelled": False,
            "moves_completed": 0,
            "total_moves": 0,
            "errors": [f"Log file not found: {log_path}"],
            "skipped": [],
            "log_path": None,
        }

    with open(log_path, 'r') as f:
        log_data = json.load(f)

    version = log_data.get("version", 1)
    reorg_root = log_data.get("root_path", "")

    # Normalize the move list + created/cleaned dirs across log versions.
    # Each normalized move is (forward_src, forward_dest) where forward_dest is
    # where media currently sits and forward_src is where to put it back.
    # "needs_inspection" marks a record left mid-rename (status="moving") whose
    # true location must be probed on disk before reversing (H2).
    reversible = []
    if version >= 2:
        created_dirs = log_data.get("created_dirs", []) or []
        for m in log_data.get("moves", []):
            status = m.get("status")
            if status == "done":
                reversible.append({
                    "src": m.get("src"),
                    "dest": m.get("dest"),
                    "kind": m.get("kind", ""),
                    "needs_inspection": False,
                    "record": m,
                })
            elif status == "moving":
                # Crash/interrupt mid-rename: don't trust the recorded status.
                # The folder is at exactly one of src/dest (os.rename is atomic).
                reversible.append({
                    "src": m.get("src"),
                    "dest": m.get("dest"),
                    "kind": m.get("kind", ""),
                    "needs_inspection": True,
                    "record": m,
                })
    else:
        # Legacy v1: action=="move" entries are the successful ones.
        created_dirs = log_data.get("cleaned_dirs", []) or []
        for m in log_data.get("moves", []):
            if m.get("action") == "move":
                reversible.append({
                    "src": m.get("source"),
                    "dest": m.get("destination"),
                    "kind": m.get("media_type", ""),
                    "needs_inspection": False,
                })

    errors = []
    skipped = []

    # --- Recreate directories that were removed during the original reorg ---
    # Shallowest-first so parent dirs exist before children.
    for d in sorted(created_dirs, key=lambda p: len(Path(p).parts)):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            errors.append(f"Failed to recreate directory {d}: {e}")

    # --- Reverse the completed moves (dest → src), in REVERSE order ---
    total = len(reversible)
    completed = 0
    cancelled = False
    for i, move in enumerate(reversible[::-1]):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        current = move["dest"]    # where the media currently is
        original = move["src"]    # where it should go back to
        if not current or not original:
            errors.append(f"Malformed log entry: {move}")
            continue

        # For a record left mid-rename ("moving"), the rename either fully
        # happened or fully didn't (os.rename is atomic) — so the folder sits
        # at exactly one of dest/src. Probe disk to decide; never clobber (H2).
        if move.get("needs_inspection"):
            at_dest = os.path.isdir(current)
            at_src = os.path.isdir(original)
            if at_dest:
                # Rename completed before the crash → reverse it like a done move.
                pass
            elif at_src:
                # Rename never happened → already in the original place, no-op.
                move["restored"] = True
                if progress_callback:
                    progress_callback({
                        "step": i + 1,
                        "total": total,
                        "action": "skipped",
                        "source": os.path.basename(original),
                        "destination": original,
                        "media_type": move.get("kind", ""),
                    })
                continue
            else:
                # At neither location — cannot safely recover this entry.
                skipped.append({
                    "destination": current,
                    "source": original,
                    "reason": "interrupted move ('moving') found at neither src nor dest — manual inspection required",
                })
                log.warning(f"Undo cannot locate interrupted move: {current} / {original}")
                if progress_callback:
                    progress_callback({
                        "step": i + 1,
                        "total": total,
                        "action": "skipped",
                        "source": os.path.basename(original),
                        "destination": original,
                        "media_type": move.get("kind", ""),
                    })
                continue

        # Refuse to clobber: if something already occupies the original source
        # path, skip this reversal and record it (finding #73).
        if os.path.exists(original):
            skipped.append({
                "destination": current,
                "source": original,
                "reason": "original source path is occupied — refused to overwrite",
            })
            log.warning(f"Undo skipped (source occupied): {current} → {original}")
            if progress_callback:
                progress_callback({
                    "step": i + 1,
                    "total": total,
                    "action": "skipped",
                    "source": os.path.basename(original),
                    "destination": original,
                    "media_type": move.get("kind", ""),
                })
            continue

        try:
            os.makedirs(os.path.dirname(original), exist_ok=True)
            os.rename(current, original)
            completed += 1
            move["restored"] = True
        except OSError as e:
            errors.append(f"Failed to restore {current} → {original}: {e}")

        if progress_callback:
            progress_callback({
                "step": i + 1,
                "total": total,
                "action": "restored",
                "source": os.path.basename(original),
                "destination": original,
                "media_type": move.get("kind", ""),
            })

    # --- Clean up ONLY the directory scaffolding the reorg itself created ---
    # Never walk/rmdir arbitrary dirs under reorg_root: in the anti-nesting case
    # (reorg_root == input_dir) that would delete pre-existing EMPTY user folders
    # under the scan target. Instead remove only the destination parent dirs we
    # created for the moves, deepest-first, and only if genuinely empty (H3).
    # A cancelled undo keeps the scaffolding so a retry can finish the job.
    if not cancelled:
        _cleanup_undo_scaffolding(reversible, reorg_root)

    # Record what was undone (L3), so a re-undo never retries restored moves
    # and a fully undone reorganize is no longer offered for undo.
    _mark_log_undone(log_path, log_data, reversible,
                     fully=not cancelled and not errors and not skipped
                     and all(m.get("restored") for m in reversible))

    return {
        "success": (not cancelled) and len(errors) == 0,
        "cancelled": cancelled,
        "moves_completed": completed,
        "total_moves": total,
        "errors": errors,
        "skipped": skipped,
        "log_path": log_path if os.path.isfile(log_path) else None,
    }


def _mark_log_undone(log_path: str, log_data: dict, reversible: List[dict],
                     fully: bool) -> None:
    """Flip restored v2 move records to "undone" and, when everything was
    restored cleanly, mark the whole log undone. Never raises."""
    changed = False
    for move in reversible:
        rec = move.get("record")
        if move.get("restored") and isinstance(rec, dict):
            rec["status"] = "undone"
            changed = True
    if fully:
        log_data["undone"] = True
        log_data["status"] = "undone"
        changed = True
    if not changed:
        return
    log_data["undone_at"] = datetime.now().isoformat()
    try:
        if os.path.isfile(log_path):
            _write_log_durable(log_path, log_data)
    except OSError as e:
        log.warning(f"Could not record the undo in {log_path}: {e}")


def _cleanup_undo_scaffolding(reversible: List[dict], reorg_root: str) -> None:
    """Remove the empty destination-parent directories the reorg created,
    deepest-first, after media has been moved back. Scoped strictly to the
    ancestor chains of move destinations (bounded by reorg_root) so it can
    never delete pre-existing user folders elsewhere under the scan tree (H3).

    A directory is removed only if it is empty apart from .DS_Store /
    _reorganize_log.json; any directory still holding real content is left
    untouched.
    """
    if not reorg_root:
        return
    reorg_root_p = Path(reorg_root)

    # Collect candidate dirs: every ancestor of each move destination that is
    # strictly inside reorg_root (not reorg_root itself or above).
    candidates = set()
    for move in reversible:
        dest = move.get("dest")
        if not dest:
            continue
        parent = Path(dest).parent
        while True:
            try:
                inside = parent.is_relative_to(reorg_root_p) and parent != reorg_root_p
            except ValueError:
                inside = False
            if not inside:
                break
            candidates.add(parent)
            parent = parent.parent

    ignore_files = {'.DS_Store', '_reorganize_log.json'}
    # Deepest-first so children are removed before their parents.
    for d in sorted(candidates, key=lambda p: len(p.parts), reverse=True):
        if not d.is_dir():
            continue
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        # Only remove if nothing significant remains.
        significant = [e for e in entries if e not in ignore_files]
        if significant:
            continue
        try:
            for e in entries:
                os.remove(os.path.join(str(d), e))
            os.rmdir(str(d))
        except OSError:
            pass


# ============================================================================
# PRE-FLIGHT CHECKS
# ============================================================================


def disk_space_error(needed_gb: float, available_gb: float) -> Optional[str]:
    """The preflight insufficient-space error, or None. Keeps 10% headroom.
    available_gb <= 0 means free space is unknown, which never blocks."""
    if available_gb > 0 and needed_gb > available_gb * 0.9:
        return (f"Insufficient disk space: need ~{needed_gb:.1f} GB, "
                f"only {available_gb:.1f} GB available")
    return None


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


def selected_card_filter(selected_sources):
    """Predicate card → bool for an optional list of card source paths
    (None = every card). Paths are compared normalized, like assignments."""
    if selected_sources is None:
        return lambda card: True
    wanted = {os.path.normpath(str(p)) for p in selected_sources}
    return lambda card: os.path.normpath(str(card.card_folder)) in wanted


def run_preflight_checks(cards: List[CardInfo], output_path: str,
                          source_path: str, bitrate: int,
                          output_mode: str = "sibling",
                          output_base: str = "",
                          profile: Optional[OutputProfile] = None,
                          selected_sources=None,
                          force_rerender: bool = False,
                          scan_root: Optional[str] = None) -> PreflightResult:
    """Run pre-flight validation before rendering.

    output_mode/output_base thread the chosen render destination through to
    proxy-STATUS detection so "complete"/"partial"/"none" is correct for the
    SAME folder render will write to — not just the scan-time sibling default
    (finding #49 residual). When output_mode=="custom_root", output_base is the
    custom destination root. Defaults to "sibling" (proxies next to source).

    profile: the output profile, used for the size estimate and so that
    proxies named with its prefix/suffix are found. None keeps the legacy
    estimate from `bitrate` (kbps).

    selected_sources: card source paths to render (None = all). Proxy dirs
    and proxy states are still worked out over EVERY card, so a card's
    collision subfolder never shifts with the selection; only the selected
    cards count toward clips_to_render / the estimate / warnings.
    force_rerender: selected cards render every clip, finished proxies too.

    Only reads: no Resolve calls, nothing deleted (refresh_destination
    reuses this for a fast destination/profile/selection change).
    """
    log.info("preflight: output_path=%r source_path=%r output_mode=%r output_base=%r",
             output_path, source_path, output_mode, output_base)
    result = PreflightResult()

    # Re-detect existing proxies for the ACTUAL chosen output_mode/output_base so
    # proxy status reflects the directory render will use. scan_input_folder ran
    # detection with the sibling default; in custom_root mode the proxies (if any)
    # live under output_base, so detect against that here (finding #49 residual).
    # Reset prior status so cards that were "complete"/"partial" under the sibling
    # default are re-evaluated for the chosen destination.
    for card in cards:
        card.proxy_status = "none"
        card.proxied_count = 0
        card.already_proxied = False
        card.proxy_folder = None
    _assign_proxy_dirs(cards, output_mode, output_base, scan_root, profile)
    _detect_existing_proxies(
        cards, Path(source_path),
        output_mode=output_mode, output_base=output_base,
        profile=profile, scan_root=scan_root,
    )

    # Surface any subtrees the scan could not read (finding #47) so the user
    # learns the proxy set may be incomplete before rendering.
    for w in get_scan_warnings():
        result.add_warning(w)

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

    # Check disk space — walk up to the nearest existing ancestor so
    # that a not-yet-created proxy folder still returns the volume's free
    # space. Surface the reason in a warning if the check still fails.
    probe = Path(output_path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        stat = shutil.disk_usage(str(probe))
        result.disk_space_available_gb = stat.free / (1024 ** 3)
        log.info("preflight: disk_usage(%s).free=%.2f GB (probe from %s)",
                 probe, result.disk_space_available_gb, output_path)
    except Exception as e:
        log.warning("disk_usage failed for %s: %s", probe, e)

    # statvfs returns 0 for some userspace filesystems (LucidLink, certain
    # SMB mounts). Fall back to parsing `df -k` which uses a different path.
    if result.disk_space_available_gb <= 0:
        try:
            df_out = subprocess.run(
                ["df", "-k", str(probe)],
                capture_output=True, text=True, timeout=5, check=True,
            ).stdout.strip().splitlines()
            if len(df_out) >= 2:
                # columns: Filesystem 1024-blocks Used Available Capacity Mounted
                cols = df_out[-1].split()
                avail_kb = int(cols[3])
                result.disk_space_available_gb = avail_kb / (1024 ** 2)
                log.info("preflight: df fallback free=%.2f GB for %s",
                         result.disk_space_available_gb, probe)
        except Exception as e:
            result.add_warning(
                f"Could not determine free space on '{probe}': {e}"
            )
            log.warning("df fallback failed for %s: %s", probe, e)

    # Report proxy status per card. Preflight only READS: finished cards are
    # skipped at render, unusable proxies are replaced when the render starts
    # (prepare_render), and the card list is left intact so a re-check (e.g.
    # after changing destination) still sees every card.
    skipped_cards = []
    pending_clips: List[MediaClip] = []
    is_selected = selected_card_filter(selected_sources)
    for card in cards:
        if not is_selected(card):
            continue
        if force_rerender:
            pending_clips.extend(card.clips)
            if card.proxied_count:
                result.add_warning(
                    f"{card.camera_label} {card.card_id}: re-rendering all "
                    f"{card.clip_count} clips — {card.proxied_count} existing "
                    f"prox{'y' if card.proxied_count == 1 else 'ies'} will be replaced")
            continue
        if card.proxy_status == "complete":
            skipped_cards.append({
                "card_id": card.card_id,
                "camera_label": card.camera_label,
                "clip_count": card.clip_count,
                "reason": "All clips already proxied",
            })
            result.add_warning(
                f"{card.camera_label} {card.card_id}: Skipping — all {card.clip_count} clips already proxied"
            )
            continue
        pending = [c for c in card.clips if clip_will_render(c)]
        pending_clips.extend(pending)
        if card.proxied_count:
            result.add_warning(
                f"{card.camera_label} {card.card_id}: {card.proxied_count} of "
                f"{card.clip_count} clips already have proxies — only the other "
                f"{len(pending)} will render"
            )
        conflicts = [c for c in card.clips if getattr(c, "proxy_conflict", False)]
        if conflicts:
            more = f" (and {len(conflicts) - 1} more)" if len(conflicts) > 1 else ""
            result.add_warning(
                f"{card.camera_label} {card.card_id}: {len(conflicts)} clip"
                f"{'' if len(conflicts) == 1 else 's'} won't render — "
                f"{conflicts[0].proxy_problem or conflicts[0].filename}{more}")
        bad = [c for c in card.clips
               if c.proxy_state == "bad" and not getattr(c, "proxy_conflict", False)]
        if bad:
            example = bad[0].proxy_problem or bad[0].filename
            more = f" (and {len(bad) - 1} more)" if len(bad) > 1 else ""
            result.add_warning(
                f"{card.camera_label} {card.card_id}: {len(bad)} existing "
                f"prox{'y is' if len(bad) == 1 else 'ies are'} unusable and will be "
                f"replaced when the render starts: {example}{more}"
            )
    result.skipped_cards = skipped_cards
    result.clips_to_render = len(pending_clips)
    result.clips_proxied = sum(card.proxied_count for card in cards if is_selected(card))

    # Estimate disk space needed (only what will actually render)
    all_clips = pending_clips
    if profile is not None:
        result.disk_space_needed_gb = estimate_output_gb(profile, all_clips)
    else:
        result.disk_space_needed_gb = estimate_proxy_size(all_clips, bitrate)
    result.space_error = disk_space_error(
        result.disk_space_needed_gb, result.disk_space_available_gb)
    if result.space_error:
        result.add_error(result.space_error)

    # No clips at all
    total_clips = sum(c.clip_count for c in cards)
    if total_clips == 0:
        result.add_error("No valid media clips found in any card")
    elif selected_sources is not None and not any(is_selected(c) for c in cards):
        result.add_error("No cards are selected for rendering")

    return result


# ============================================================================
# RESOLVE INTEGRATION
# ============================================================================


def _within(path: Path, root: str) -> bool:
    try:
        return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(root))
    except (OSError, ValueError):
        return False


def _find_camera_type_folder(card: CardInfo, scan_root: Optional[str] = None) -> str:
    """
    Find the camera type folder for proxy output routing.
    Returns the folder that should get a _Proxy sibling.
    e.g., Videos/AlexaMini/... → Videos/AlexaMini
    e.g., Videos/C300Mk3/... → Videos/C300Mk3
    e.g., Videos/FX3/... → Videos/FX3

    The walk never goes above `scan_root` (default: the card's own
    `scan_root`, the folder the user scanned): folders outside the pick are
    not ours to name proxies after.
    """
    if not card.clips:
        return card.card_folder

    # Cardless iPhone/iPad folder: the source folder itself is the routing
    # anchor — its PARENT receives `iPhone_Proxy` (see _proxy_base_name_for).
    # Never walk up to a Videos/ ancestor here: that would name the proxy
    # folder after whatever the phone folder happened to be nested in.
    if _is_apple_device_card(card.clips):
        return card.card_folder
    # Unidentified clips (no detector claimed them): the folder is all we
    # know, so its proxies go beside it ({Folder}_Proxy), never beside some
    # unrelated Media/ or Videos/ ancestor.
    if _is_unidentified_detection(card.clips):
        return card.card_folder

    # Find the camera type folder by looking for a folder that has
    # or would have a _Proxy sibling. The camera type folder is identified
    # as the highest-level folder that contains camera-specific content.

    # Use card_folder as starting point — it's where clips were found.
    card_folder = Path(card.card_folder)

    # Walk up from card_folder, checking if siblings include _Proxy folders
    # or if the parent has a project-level name like "Videos".
    root = scan_root or card.scan_root
    if root and not _within(card_folder, root):
        root = None   # card outside the scanned folder: no bound to apply
    root_real = os.path.realpath(root) if root else None
    current = card_folder
    while current != current.parent:
        if root_real is not None and os.path.realpath(current) == root_real:
            break   # reached the scanned folder: never walk above it
        parent = current.parent
        # Check if parent contains other _Proxy folders (sign we're at camera type level)
        try:
            siblings = [d.name for d in parent.iterdir() if d.is_dir()]
        except OSError:
            break
        # finding #46: only treat a "_Proxy" sibling as the boundary when it is
        # THIS folder's own proxy sibling ("{current.name}_Proxy"). A stray,
        # unrelated *_Proxy folder (e.g. a leftover top-level "OldCard_Proxy")
        # must NOT make the walk stop at a shared parent — that would collapse
        # every distinct card into one camera-type folder and one _Proxy folder.
        if f"{current.name}_Proxy" in siblings:
            return str(current)
        # Check if parent name is a common project folder name
        if parent.name.lower() in ('videos', 'source', 'footage', 'media', 'raw'):
            return str(current)
        current = parent

    return str(card_folder)


def _is_unidentified_detection(clips: List[MediaClip]) -> bool:
    """True when scan-time detection claimed none of these clips (catch-all
    "Unknown" card), whatever label the user assigned since."""
    return bool(clips) and all(
        getattr(getattr(c, "detection", None), "camera_type", None)
        == UNIDENTIFIED_CAMERA_TYPE
        for c in clips
    )


def _is_apple_device_card(clips: List[MediaClip]) -> bool:
    """True when the clips were detected as an Apple device (iPhone/iPad)
    recording. Judged on the scan-time detection ecosystem, which survives
    preflight label refinement and user assignments."""
    return any(
        getattr(getattr(c, "detection", None), "camera_type", None)
        == APPLE_DEVICE_ECOSYSTEM
        for c in clips
    )


def _proxy_base_name_for(camera_label: str, clips: List[MediaClip]) -> Optional[str]:
    """Leaf-name override for `_proxy_base_dir`, or None for the default
    `{cameraFolder.name}_Proxy`.

    iPhone/iPad clips are transferred "cardless" into an arbitrarily named
    folder ("Phone Clips", "josh iphone", ...), so their proxies go to
    `{label}_Proxy` — e.g. `iPhone_Proxy` — NEXT TO the source folder: the
    folder's own name is not a camera name. The label passes through
    sanitize_label so a user-assigned label can never become an unsafe path
    component.
    """
    if not _is_apple_device_card(clips):
        return None
    return f"{sanitize_label(camera_label, fallback=APPLE_DEVICE_ECOSYSTEM)}_Proxy"


def _proxy_base_dir(camera_folder: str, output_mode: str,
                    output_base: str,
                    base_name: Optional[str] = None) -> Optional[Path]:
    """The camera-type-level `_Proxy` folder for a card, BEFORE any per-card
    disambiguation subfolder.

      sibling  (default): {cameraFolder}/../{cameraFolder.name}_Proxy
      custom_root:        {output_base}/{cameraFolder.name}_Proxy

    `base_name` replaces the `{cameraFolder.name}_Proxy` leaf. It is set (via
    `_proxy_base_name_for`) for cardless iPhone/iPad folders, whose proxies
    land in `iPhone_Proxy` beside the source folder whatever that folder is
    called.
    """
    if not camera_folder:
        return None
    cam_path = Path(camera_folder)
    proxy_base_name = base_name or f"{cam_path.name}_Proxy"
    if output_mode == "custom_root" and output_base:
        return Path(output_base) / proxy_base_name
    if _is_volume_root(cam_path):
        # A card mounted (or picked) as a whole volume: its sibling would be
        # /Volumes/T7_Proxy (the mount table, not a drive). Put the proxy
        # folder inside the volume instead.
        return cam_path / proxy_base_name
    return cam_path.parent / proxy_base_name


def _is_volume_root(path: Path) -> bool:
    """True for a filesystem root / mount point (e.g. /Volumes/T7), where a
    sibling folder can't be created on the same drive."""
    parent = path.parent
    if parent == path or parent == Path("/Volumes"):
        return True
    try:
        return os.path.ismount(path)
    except OSError:
        return False


def _casefold_key(name: str) -> str:
    """Case-insensitive dedupe key. os.path.normcase is a no-op on macOS/Linux
    (finding HOLE 2), so use str.casefold() to guarantee two names differing
    only in case are treated as colliding on case-insensitive filesystems
    (APFS, exFAT, SMB)."""
    return name.casefold()


def _card_proxy_stems(clips: List[MediaClip]) -> set:
    """Casefolded union of every acceptable proxy stem across `clips`.

    This is the card's proxy filename footprint: two cards whose footprints are
    disjoint can share one flat `_Proxy` folder — their renders cannot
    overwrite each other and stem-scoped cleanup/detection cannot confuse their
    files. Casefolded because the output filesystem may be case-insensitive
    (APFS/exFAT/SMB), where `a001.mov` and `A001.mov` are the same file."""
    stems: set = set()
    for clip in clips:
        stems |= {s.casefold() for s in _acceptable_proxy_stems(clip)}
    return stems


def _resolve_proxy_subfolders(
        entries: List[Tuple[Optional[str], str, Optional[int], set]]
) -> List[Optional[str]]:
    """Shared collision resolver for `_assign_proxy_dirs` (scan side) and
    `_finalize_spec_proxy_dirs` (render side), so both always agree.

    Each entry is `(base_dir_key, card_leaf, offload_index, proxy_stems)` for
    one distinct card; returns a parallel list of disambiguation subfolders
    (None = write flat into the base `_Proxy` folder).

    A card gets a subfolder ONLY when it shares its base `_Proxy` folder with
    another card AND their proxy filename stems actually overlap (casefolded).
    Cards with disjoint stems — e.g. two ARRI reels C001R3HC/C002R3HC whose
    clips embed the reel name — coexist flat in one folder per camera model:
    nothing can overwrite, and cleanup/detection are already stem-scoped.
    Stem overlap is judged on the full ACCEPTABLE stem set (which for RED
    includes the first-segment alias), so any pair whose files detection or
    cleanup could mistake for each other is still separated (fail-safe).

    Subfolder names keep the HOLE 2 guarantees: the card folder's leaf name
    ALWAYS suffixed with the offload index or an ordinal, deduped under
    casefold, so two colliding cards get numerically distinct subfolders even
    on a case-insensitive filesystem.
    """
    subfolders: List[Optional[str]] = [None] * len(entries)
    groups: Dict[str, List[int]] = defaultdict(list)
    for i, (base_key, _leaf, _oi, _stems) in enumerate(entries):
        if base_key is not None:
            groups[base_key].append(i)

    for base_key, idxs in groups.items():
        if len(idxs) <= 1:
            continue  # base folder is already unique to this card
        # Stems present on 2+ cards of this group mark a real filename
        # collision; only the cards carrying such a stem need disambiguation.
        counts: Dict[str, int] = defaultdict(int)
        for i in idxs:
            for stem in entries[i][3]:
                counts[stem] += 1
        colliding = [i for i in idxs
                     if any(counts[stem] > 1 for stem in entries[i][3])]
        used: set = set()
        for j, i in enumerate(colliding):
            _bk, leaf, offload_index, _stems = entries[i]
            leaf = leaf or "offload"
            ordinal = offload_index if offload_index is not None else (j + 1)
            candidate = f"{leaf}_{ordinal}"
            extra = 2
            unique = candidate
            while _casefold_key(unique) in used:
                unique = f"{candidate}_{extra}"
                extra += 1
            used.add(_casefold_key(unique))
            subfolders[i] = unique
    return subfolders


def _usable_proxy_count(files_by_stem, clips: List[MediaClip],
                        profile: Optional[OutputProfile] = None) -> int:
    """How many of `clips` have a usable proxy among `files_by_stem`
    (renamed `{prefix}{stem}{suffix}` stems count when `profile` renames)."""
    n = 0
    for clip in clips:
        for stem in sorted(_acceptable_proxy_stems(clip, profile)):
            if any(_proxy_problem(p, clip, size, mtime,
                                  profile=profile if profile and profile.is_emotion_studios else None) is None
                   for p, size, mtime in files_by_stem.get(stem, [])):
                n += 1
                break
    return n


def _keep_flat_proxy_owner(bases: List[Optional[Path]],
                           clips_per_card: List[List[MediaClip]],
                           subfolders: List[Optional[str]],
                           profile: Optional[OutputProfile] = None) -> None:
    """M3: a card rendered alone writes flat into `{Camera}_Proxy/`. When a
    second card with the same clip names arrives, both would move to
    per-card subfolders and the first card's finished proxies would vanish
    from view (and be rendered again). If EXACTLY ONE of the colliding cards
    has usable proxies in the flat folder (and none in its own subfolder), it
    keeps the flat folder; only the newcomer(s) get subfolders. Ambiguous
    (several claimants) keeps everyone in subfolders (fail-safe). In place."""
    groups: Dict[str, List[int]] = defaultdict(list)
    for i, (base, sub) in enumerate(zip(bases, subfolders)):
        if base is not None and sub is not None:
            groups[_casefold_key(str(base))].append(i)
    for idxs in groups.values():
        base = bases[idxs[0]]
        try:
            if not base.is_dir():
                continue
        except OSError:
            continue
        flat = _proxy_files_by_stem(base)
        if not flat:
            continue
        claimants = []
        for i in idxs:
            if not _usable_proxy_count(flat, clips_per_card[i], profile):
                continue
            own = base / subfolders[i]
            if own.is_dir() and _usable_proxy_count(_proxy_files_by_stem(own),
                                                    clips_per_card[i], profile):
                continue
            claimants.append(i)
        if len(claimants) == 1:
            log.info(f"Proxy folder {base}: keeping the card with finished "
                     "proxies there flat; colliding cards use subfolders")
            subfolders[claimants[0]] = None


def _assign_proxy_dirs(cards: List[CardInfo], output_mode: str = "sibling",
                       output_base: str = "",
                       scan_root: Optional[str] = None,
                       profile: Optional[OutputProfile] = None) -> None:
    """Assign each card a disambiguation subfolder iff it shares a camera-type
    `_Proxy` folder with another distinct card whose proxy FILENAMES overlap
    (findings #24 #46 #49), for the ACTUAL chosen output_mode/output_base
    (HOLE 1).

    Runs once over the WHOLE card set so it can see real collisions. The
    grouping key is the card's REAL base `_Proxy` folder under the chosen mode:
    in custom_root mode that base is `{output_base}/{cam_leaf}_Proxy`, keyed
    only on the camera-folder leaf name, so every card sharing a leaf (e.g.
    "FX6") across the drive lands in one group — sibling-only keying missed
    this (HOLE 1).

    Within a group, the collision test is stem overlap (`_card_proxy_stems`):
    cards whose proxy filenames are disjoint keep `proxy_subfolder = None` and
    share the flat per-camera folder (the layout editors expect); only cards
    that would actually write/clean the same filenames are separated into
    per-card subfolders (see `_resolve_proxy_subfolders`).
    """
    entries: List[Tuple[Optional[str], str, Optional[int], set]] = []
    bases: List[Optional[Path]] = []
    for card in cards:
        card.proxy_subfolder = None
        base = _proxy_base_dir(_find_camera_type_folder(card, scan_root), output_mode,
                               output_base,
                               _proxy_base_name_for(card.camera_label, card.clips))
        # casefold so case-insensitive filesystems don't hide a collision
        base_key = _casefold_key(str(base)) if base is not None else None
        entries.append((base_key, Path(card.card_folder).name,
                        card.offload_index, _card_proxy_stems(card.clips)))
        bases.append(base)
    subs = _resolve_proxy_subfolders(entries)
    _keep_flat_proxy_owner(bases, [card.clips for card in cards], subs, profile)
    for card, sub in zip(cards, subs):
        card.proxy_subfolder = sub


def _spec_proxy_dir(spec: "TimelineSpec", output_mode: str,
                    output_base: str) -> str:
    """Render-side twin of `derive_proxy_dir`, computed from the carried spec
    fields. Uses the SAME `_proxy_base_dir` formula + the spec's finalized
    `proxy_subfolder`, so render and detection/cleanup can never disagree."""
    base = _proxy_base_dir(spec.camera_folder, output_mode, output_base,
                           _proxy_base_name_for(spec.camera_label, spec.clips))
    if base is None:
        return output_base
    if spec.proxy_subfolder:
        base = base / spec.proxy_subfolder
    return str(base)


def _finalize_spec_proxy_dirs(specs: List["TimelineSpec"], output_mode: str,
                              output_base: str,
                              profile: Optional[OutputProfile] = None) -> None:
    """Authoritatively (re)assign each spec's `proxy_subfolder` for the ACTUAL
    output_mode/output_base, then store the resolved directory on the spec.

    `build_timeline_specs` runs without knowing the chosen mode (the bridge
    calls it before render), so its sibling-default assignment can be wrong for
    custom_root (HOLE 1). This runs at render time, when the mode IS known, and
    recomputes collisions against the real base dirs so every card whose
    filenames could collide gets a DISTINCT proxy directory in whichever mode
    is actually used.

    All specs from one card (mixed-spec timelines) share that card's identity
    `(card_folder, camera_folder, offload_index)`, so they get the SAME
    subfolder; collisions are detected across DISTINCT cards only, using the
    same stem-overlap rule as `_assign_proxy_dirs` (via
    `_resolve_proxy_subfolders`), so render and detection/cleanup always agree.
    """
    # Group specs by card identity so multiple specs of one card stay together.
    by_card: Dict[Tuple[str, str, Optional[int]], List["TimelineSpec"]] = defaultdict(list)
    order: List[Tuple[str, str, Optional[int]]] = []
    for s in specs:
        key = (s.card_folder, s.camera_folder, s.offload_index)
        if key not in by_card:
            order.append(key)
        by_card[key].append(s)

    # One entry per distinct card: its real base _Proxy dir under the chosen
    # mode plus the union of proxy stems across all its specs.
    entries: List[Tuple[Optional[str], str, Optional[int], set]] = []
    bases: List[Optional[Path]] = []
    card_clips: List[List[MediaClip]] = []
    for key in order:
        card_folder, camera_folder, offload_index = key
        card_specs = by_card[key]
        all_clips = [c for s in card_specs for c in s.clips]
        base = _proxy_base_dir(camera_folder, output_mode, output_base,
                               _proxy_base_name_for(card_specs[0].camera_label, all_clips))
        base_key = _casefold_key(str(base)) if base is not None else None
        stems: set = set()
        for s in card_specs:
            stems |= _card_proxy_stems(s.clips)
        entries.append((base_key, Path(card_folder).name, offload_index, stems))
        bases.append(base)
        card_clips.append(all_clips)

    subs = _resolve_proxy_subfolders(entries)
    _keep_flat_proxy_owner(bases, card_clips, subs, profile)
    for key, sub in zip(order, subs):
        for s in by_card[key]:
            s.proxy_subfolder = sub

    # Stash the resolved directory string on each spec for render to use.
    for s in specs:
        s.proxy_dir = _spec_proxy_dir(s, output_mode, output_base)


def derive_proxy_dir(card: CardInfo, output_mode: str = "sibling",
                     output_base: str = "",
                     scan_root: Optional[str] = None) -> str:
    """Single source of truth for a card's proxy output directory.

    Both proxy *detection* (`_detect_existing_proxies`, which sets
    `card.proxy_folder` used by cleanup) and proxy *render*
    (`render_proxies`/`build_timeline_specs`) derive the proxy folder from THIS
    function (or, for render, the identical formula on the carried spec fields),
    so detection-time cleanup and render-time output can never target different
    directories (finding #49).

    The result is CARD/OFFLOAD-scoped (findings #24, #46): a per-card
    disambiguation subfolder (`card.proxy_subfolder`, assigned by
    `_assign_proxy_dirs`) is appended whenever this card shares a camera-type
    `_Proxy` folder with another distinct card whose proxy FILENAMES overlap,
    so proxies cannot overwrite each other and a partial cleanup of one card
    cannot delete another's proxies. Cards with disjoint filenames share the
    flat per-camera folder — stem-scoped cleanup/detection keeps them safe.

      sibling  (default): {cameraFolder}/../{cameraFolder.name}_Proxy[/{sub}]
      custom_root:        {output_base}/{cameraFolder.name}_Proxy[/{sub}]
      iPhone/iPad (cardless): {sourceFolder}/../iPhone_Proxy[/{sub}]  (sibling)
                              {output_base}/iPhone_Proxy[/{sub}]      (custom)

    Falls back to output_base (or the card folder) only when no camera-type
    folder can be determined — never to a shared label-only folder (#24).
    """
    base = _proxy_base_dir(_find_camera_type_folder(card, scan_root), output_mode,
                           output_base,
                           _proxy_base_name_for(card.camera_label, card.clips))
    if base is None:
        return output_base or card.card_folder
    if card.proxy_subfolder:
        base = base / card.proxy_subfolder
    return str(base)


def build_timeline_specs(cards: List[CardInfo], output_mode: str = "sibling",
                         output_base: str = "", clip_filter=None,
                         final_dirs: bool = False,
                         scan_root: Optional[str] = None,
                         profile: Optional[OutputProfile] = None) -> List[TimelineSpec]:
    """
    Group clips into timeline specs.
    Each card becomes one timeline, unless a card has mixed specs.

    output_mode/output_base are best-effort here (the bridge calls this before
    the mode is finalized); render_proxies re-finalizes per-spec proxy dirs for
    the actual mode via _finalize_spec_proxy_dirs, so the authoritative
    assignment always matches what render writes (HOLE 1).

    clip_filter: only clips it accepts go into timelines (resume: clips with
    no usable proxy). Proxy dirs are still assigned from EVERY clip of EVERY
    card, so a subset lands in the same folder as the card's other proxies.
    final_dirs: the caller passed the real output mode, so each spec's
    proxy_dir is set from its card now and render keeps it.
    """
    specs = []

    # Ensure every card has its card/offload-scoped proxy subfolder assigned, so
    # render derives the SAME directory detection/cleanup used (#24 #46 #49).
    # Idempotent — recomputes from the full card set regardless of entry path.
    _assign_proxy_dirs(cards, output_mode, output_base, scan_root, profile)

    for card in cards:
        active_clips = [c for c in card.clips if clip_filter is None or clip_filter(c)]
        if not active_clips:
            continue
        card_proxy_dir = (derive_proxy_dir(card, output_mode, output_base, scan_root)
                          if final_dirs else "")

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
        camera_folder = _find_camera_type_folder(card, scan_root)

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
                card_folder=card.card_folder,
                offload_index=card.offload_index,
                proxy_subfolder=card.proxy_subfolder,
                proxy_dir=card_proxy_dir,
                proxy_dir_final=final_dirs,
            )
            specs.append(spec)

    specs.sort(key=lambda s: s.timeline_name)
    return specs


def prepare_render(cards: List[CardInfo], scan_dir: str,
                   output_mode: str = "sibling", output_base: str = "",
                   profile: Optional[OutputProfile] = None,
                   selected_sources=None,
                   force_rerender: bool = False,
                   scan_root: Optional[str] = None) -> RenderPlan:
    """Decide exactly what to render, for the chosen destination.

    1. Assign proxy dirs over the FULL card set (finished cards included), so
       subfolder decisions match detection and a new card can't land in a
       finished card's folder.
    2. Re-detect proxies now (not trusting a stale preflight): files may have
       changed since.
    3. Delete only UNUSABLE proxies ("bad" clips), card- and stem-scoped.
    4. Build timelines from the clips without a usable proxy (resume): a
       render that stopped at clip 180 of 205 renders the last 25.

    `profile` makes steps 2-3 also recognize proxies named with its file name
    prefix/suffix, so a finished `A001C003_Proxy.mov` counts as done.

    `selected_sources` (card source paths, None = all) limits steps 3-4 to
    those cards; steps 1-2 still cover every card so subfolders never shift.
    `force_rerender` renders every clip of the selected cards, finished ones
    too. Usable proxies are NOT deleted first: the render writes over them
    (or, for renamed profiles, the verified staging file replaces them), so a
    failed re-render never leaves a clip with no proxy at all.
    """
    _assign_proxy_dirs(cards, output_mode, output_base, scan_root, profile)
    _detect_existing_proxies(cards, Path(scan_dir), output_mode, output_base,
                             profile=profile, scan_root=scan_root)
    is_selected = selected_card_filter(selected_sources)
    chosen = [card for card in cards if is_selected(card)]
    # Resized renders stage output. Keep the old file until its replacement
    # passes verification, including when the old file has the wrong raster.
    removed = 0
    if profile is None or (profile.resolution == "source" and not profile.is_emotion_studios):
        removed = sum(remove_unusable_proxies(card, profile) for card in chosen)
    chosen_clips = {id(c) for card in chosen for c in card.clips}
    specs = build_timeline_specs(
        cards, output_mode, output_base,
        clip_filter=lambda c: id(c) in chosen_clips and clip_will_render(c, force_rerender),
        final_dirs=True,
        scan_root=scan_root,
        profile=profile,
    )
    to_render = sum(len(s.clips) for s in specs)
    if force_rerender:
        done, complete = 0, 0
    else:
        done = sum(card.proxied_count for card in chosen)
        complete = sum(1 for card in chosen if card.proxy_status == "complete")
    log.info(f"Render plan: {to_render} clips to render, {done} already have "
             f"proxies ({complete} cards complete), {removed} unusable removed")
    return RenderPlan(specs, to_render, done, removed, complete)


# ============================================================================
# RENDER LOG
# ============================================================================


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

    # Step 5: Render only what still needs a proxy (resume)
    plan = prepare_render(cards, input_path, "sibling", output_path)
    if not plan.specs:
        log.info("Every clip already has a usable proxy; nothing to render.")
        return True
    results = render_proxies(
        resolve, plan.specs, output_path,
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


# resolve_backend reaches the engine-owned proxy helpers through this module.
_mod = sys.modules.get(__name__)
if _mod is not None:
    _resolve_backend._bind_engine(_mod)


if __name__ == "__main__":
    main()
