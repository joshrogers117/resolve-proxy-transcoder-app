"""
Shared constants, label sanitization and dataclasses for the proxy transcoder.

Split out of resolve_proxy_transcode.py (which re-exports every name here, so
``from resolve_proxy_transcode import CardInfo`` keeps working). This module
has no engine logic and imports nothing from the engine, so detectors, the
Resolve backend and the bridge can all depend on it without import cycles.
"""

import re
from dataclasses import dataclass, field
from typing import Optional, List, Tuple

from detectors import CameraDetectionResult
from output_profiles import OutputProfile, auto_bitrate_kbps


# ============================================================================
# CONSTANTS
# ============================================================================

# Legacy CAMERA_STRUCTURES dict preserved for reference and backward compatibility
# with any code that checks `cam_type in CAMERA_STRUCTURES` to identify generic types.
CAMERA_STRUCTURES = {
    "Canon_MXF": {"extensions": {".mxf"}},
    "Canon_CRM": {"extensions": {".crm"}},
    "Canon_MP4": {"extensions": {".mp4"}},
    "ARRI": {"extensions": {".mxf", ".ari", ".mov"}},
    "Sony": {"extensions": {".mp4", ".mxf"}},
    "RED": {"extensions": {".r3d"}},
    "Blackmagic": {"extensions": {".braw"}},
}


# Video extensions we process
VIDEO_EXTENSIONS = {
    ".mxf", ".mp4", ".mov", ".r3d", ".braw", ".ari",
    ".crm", ".rmf", ".dng", ".nev", ".insv",
}


# Catch-all for real video no camera detector claims (scan_input_folder): the
# clip still gets proxied, but its card is "Unidentified" and always needs the
# user to name the camera before reorganize will move it. .dng is NOT caught
# here — a bare .dng is a still or a CinemaDNG frame, handled by the photo
# rules and the unclassified-media net, never as a clip.
UNIDENTIFIED_CAMERA_TYPE = "Unknown"


UNIDENTIFIED_LABEL = "Unidentified"


UNIDENTIFIED_REVIEW_REASON = "unidentified-camera"


_CATCH_ALL_EXCLUDED_EXTENSIONS = frozenset({".dng"})


# Extensions to skip (audio-only, sidecar, system files)
# Note: Photo extensions removed — now handled by PhotoDetector in detectors.py
SKIP_EXTENSIONS = {
    ".wav", ".bwf", ".xml", ".xmp", ".srt", ".ale",
    ".bin", ".cif", ".mif", ".thm", ".ds_store",
}


# Minimum clip duration in seconds to not be considered a phantom clip
MIN_CLIP_DURATION_SEC = 1.0


# Generic ecosystem / brand tokens that the detectors emit when they cannot
# resolve a specific camera model. These are NOT safe to use as a model-folder
# name (we don't actually know the body), so a card whose label is one of these
# must be routed to user review rather than auto-moved into Videos/{model}/.
#
# Enumerated from detectors.py: every camera_type the detectors set, plus the
# bare "Canon" token used in the Canon raw-string fallback gates, and "Photo".
GENERIC_ECOSYSTEM_LABELS = frozenset({
    "RED",
    "Blackmagic",
    "Canon",
    "Canon_MXF",
    "Canon_MP4",
    "Canon_CRM",
    "Sony",
    "ARRI",
    # Apple device recording whose model is neither iPhone nor iPad (a Mac
    # screen capture, unknown device). "iPhone"/"iPad" themselves are REAL
    # routing labels (Videos/iPhone, iPhone_Proxy), not generic tokens.
    "Apple",
    # Header-marker brands whose model wasn't found (Phase 2 detectors).
    "DJI",
    "Panasonic",
    "GoPro",
    "Nikon",
    "Atomos",
    "Fujifilm",
    "Insta360",
    "Photo",
    "Unknown",
    "Unknown_Recorder",
    # Catch-all video no detector claimed.
    "Unidentified",
})


# Characters allowed in a sanitized path-component label.
_SANITIZE_ALLOWED = re.compile(r'[^A-Za-z0-9 _.+\-]')


_SANITIZE_WS_RUN = re.compile(r'\s+')


_SANITIZE_CTRL = re.compile(r'[\x00-\x1f\x7f]')


_SANITIZE_MAX_LEN = 40


def sanitize_label(label: Optional[str], fallback: str) -> str:
    """Sanitize a camera/recorder model label for use as a filesystem path
    component. Header/metadata/Resolve-derived labels are untrusted and must
    never become a literal folder name without passing through here.

    Rules (findings #6 #7 #16 #60):
      - None/empty (after processing) → return fallback.
      - Remove path separators / traversal: '/', '\\', ':', and any '..'.
      - Strip ASCII control chars; collapse internal whitespace runs to '_'.
      - Restrict to charset [A-Za-z0-9 _.+-]; drop anything else.
      - Convert remaining spaces to '_'. Trim leading/trailing '._- '.
      - Cap length to 40 chars.
      - Empty result → return fallback.
    """
    if label is None:
        return fallback

    s = str(label)

    # Strip ASCII control characters first.
    s = _SANITIZE_CTRL.sub('', s)

    # Remove path separators and traversal sequences. Order matters: drop the
    # separators, then collapse any '..' runs so e.g. "a/../b" cannot escape.
    s = s.replace('/', '').replace('\\', '').replace(':', '')
    while '..' in s:
        s = s.replace('..', '')

    # Collapse internal whitespace runs to a single '_'.
    s = _SANITIZE_WS_RUN.sub('_', s)

    # Restrict to the safe charset (drop anything else).
    s = _SANITIZE_ALLOWED.sub('', s)

    # Any remaining spaces (none should survive the WS collapse, but be safe).
    s = s.replace(' ', '_')

    # Trim leading/trailing dot/underscore/hyphen/space.
    s = s.strip('._- ')

    # Cap length, then re-trim in case the cut landed on a trim char.
    if len(s) > _SANITIZE_MAX_LEN:
        s = s[:_SANITIZE_MAX_LEN].strip('._- ')

    if not s:
        return fallback
    return s


@dataclass
class MediaClip:
    """A single media file discovered on a card."""
    path: str
    filename: str
    extension: str
    card_id: str           # e.g., "A001", "B005" (extracted from filename)
    camera_type: str       # e.g., "ARRI", "Sony", "Canon_MXF"
    card_folder: str       # the folder this was found in
    # Detection evidence from evidence-fusion architecture
    detection: Optional[CameraDetectionResult] = None
    # Detection-confidence propagation (Phase 0 — findings #1 #15 #16 #23 #31)
    detection_confidence: str = "inferred"
    detection_candidates: List[Tuple[str, str]] = field(default_factory=list)
    conflict_reason: Optional[str] = None
    # Populated after Resolve import:
    width: Optional[int] = None
    height: Optional[int] = None
    fps: Optional[float] = None
    audio_channels: Optional[int] = None
    codec: Optional[str] = None
    duration_sec: Optional[float] = None
    is_phantom: bool = False
    # Existing-proxy state for this clip, set by _detect_existing_proxies:
    # "ok" (a finished proxy of the right length), "bad" (a same-name file
    # that's unfinished, too short, too small or stale; replaced at render
    # start) or "missing". Only clips that aren't "ok" are rendered.
    proxy_state: str = "missing"
    proxy_problem: Optional[str] = None
    # custom_root only (H3): the same-name file is a FINISHED proxy that fails
    # only length / frame rate / age, i.e. most likely another shoot's clip
    # with the same name in a shared output root. It is never deleted or
    # rendered over automatically (Re-render or a fresh folder is required).
    proxy_conflict: bool = False
    # True once preflight's Resolve import matched and read this clip (the
    # bridge caches those reads per (path, mtime, size)).
    resolve_props_read: bool = False


@dataclass
class CardInfo:
    """A detected camera card with all its clips."""
    card_id: str           # e.g., "A001"
    camera_type: str       # e.g., "ARRI", "Canon_MXF"
    camera_label: str      # user-friendly: "AlexaMini", "C300Mk3"
    card_folder: str       # path to the card folder
    clips: List[MediaClip] = field(default_factory=list)
    already_proxied: bool = False   # True if all clips have existing proxies
    proxied_count: int = 0          # Number of clips with a usable proxy
    proxy_bad_count: int = 0        # Clips whose same-name proxy is unusable
    proxy_conflict_count: int = 0   # Of those, finished proxies of another clip (H3)
    # Detection evidence aggregated from clips
    detection: Optional[CameraDetectionResult] = None
    # Card identity collision tracking (Phase 2)
    offload_index: Optional[int] = None
    collision_warning: Optional[str] = None
    # Proxy status (Phase 3): "none", "partial", "complete"
    proxy_status: str = "none"
    proxy_folder: Optional[str] = None
    # Per-card proxy disambiguation (Phase 4 — findings #24 #46 #49).
    # When two distinct cards would otherwise resolve to the SAME camera-type
    # "_Proxy" folder, each is assigned a unique subfolder name here so their
    # proxies cannot overwrite each other and a partial cleanup of one cannot
    # delete another card's proxies. None = the base "_Proxy" folder is already
    # unique to this card (the common case) and no subfolder is used.
    proxy_subfolder: Optional[str] = None
    # Needs-review gate (Phase 0 — findings #1 #15 #16 #17 #23 #31)
    # When True the engine refuses to auto-route this card during reorganize;
    # it is surfaced for user assignment instead of moving irreplaceable media.
    needs_review: bool = False
    review_reason: str = ""
    suggested_label: str = ""
    candidates: List[Tuple[str, str]] = field(default_factory=list)
    # User-assignment override (Phase 5). Set True when the user explicitly
    # confirmed routing a card that was blocked for a NON-identity safety reason
    # (e.g. unclassified-media). Lets the planner honor an explicit override of
    # a content-hazard block while still defaulting to fail-safe.
    assignment_confirmed: bool = False
    # Per-card shoot-date override from a user assignment ("YYYYMMDD"), or the
    # reason the supplied date was rejected (the card is then blocked rather
    # than filed under a date the user didn't ask for).
    date_override: Optional[str] = None
    date_override_error: Optional[str] = None
    # Scan-time (or post-preflight) identity, before any user assignment:
    # every apply_card_assignments call restores it first, so withdrawing a
    # label or date puts the card back exactly as detection left it.
    _orig_identity: Optional[dict] = field(default=None, repr=False)
    # The folder the user scanned. Proxy routing never walks above it
    # (_find_camera_type_folder), whichever caller derives the proxy dir.
    scan_root: Optional[str] = None

    @property
    def clip_count(self) -> int:
        return len(self.clips)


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
    # Card identity carried through so render derives the SAME card-scoped proxy
    # dir as detection/cleanup (findings #24 #46 #49).
    card_folder: str = ""    # the card/offload folder this spec came from
    offload_index: Optional[int] = None  # set when this card_id collided
    # Pre-assigned proxy-disambiguation subfolder (mirrors CardInfo.proxy_subfolder).
    proxy_subfolder: Optional[str] = None
    # Final resolved proxy directory for the chosen output_mode/output_base,
    # set by _finalize_spec_proxy_dirs() at render time so render uses exactly
    # the directory detection/cleanup target.
    proxy_dir: str = ""
    # True when proxy_dir came from prepare_render(), i.e. from the card's own
    # derive_proxy_dir() over the FULL card set for the chosen mode. Render
    # then keeps it: re-deciding subfolders from only the clips being
    # rendered could drop a subfolder and write into another card's folder.
    proxy_dir_final: bool = False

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
        return auto_bitrate_kbps(self.width, self.height, self.fps)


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
    # Render settings Resolve refused for this job (audio codec, bitrate...).
    # The job still rendered; these are surfaced so it isn't silent.
    warnings: List[str] = field(default_factory=list)
    # Clips whose proxy is missing or failed verification after the render,
    # as "filename: problem". The next run renders exactly these again.
    failed_clips: List[str] = field(default_factory=list)
    _expected_stems: Optional[set] = field(default=None, repr=False)
    # The clips this job rendered; post-render verification checks each one's
    # proxy (finished container, right length).
    _expected_clips: Optional[List["MediaClip"]] = field(default=None, repr=False)
    # Extension(s) this job's profile writes. Post-render verification counts
    # only these, so a leftover file from another profile can't pass as output.
    _output_extensions: Optional[frozenset] = field(default=None, repr=False)
    # The output profile this job rendered with (file name prefix/suffix).
    _profile: Optional[OutputProfile] = field(default=None, repr=False)
    # Set when the profile renames proxies: Resolve wrote source-named files
    # into this private staging folder inside output_dir, and post-render
    # verification moves each verified one to {prefix}{stem}{suffix}{ext}.
    _staging_dir: Optional[str] = field(default=None, repr=False)
    # True when the job exported audio, so a proxy of a clip with audio that
    # came out with no sound track is flagged. False (unknown) skips the check.
    _export_audio: bool = field(default=False, repr=False)
    # force_rerender job: an existing proxy must not count as this render's
    # output. With staging (the norm) only staged files are looked at; without
    # it, files older than _render_started_at are rejected.
    _force_rerender: bool = field(default=False, repr=False)
    # time.time() right before StartRendering.
    _render_started_at: Optional[float] = field(default=None, repr=False)


# Panasonic P2: CONTENTS/ subfolders that hold the card's non-video parts.
# They belong to the P2 card (VIDEO is the only one transcoded): AUDIO holds
# per-channel audio MXF essence (never a video card), CLIP the clip XML, ICON
# thumbnails (.BMP), PROXY in-camera proxies and VOICE voice memos.
P2_COMPANION_DIRS = frozenset({"AUDIO", "CLIP", "ICON", "PROXY", "VOICE"})


class ReorgCancelled(Exception):
    """Raised internally when a reorganize is cancelled between moves."""
    pass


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
class ReorgConflict:
    """A destination collision in a reorganization plan."""
    move_indices: List[int]      # Indices of moves that collide
    destination: str             # The contested destination path
    conflict_type: str           # "duplicate_card", "duplicate_report", "cross_type"


@dataclass
class ReorgPlan:
    """Complete reorganization plan."""
    job_name: str
    root_path: str       # where the reorganized structure will be created
    scan_path: str = ""  # original input path — used for cleanup walk root
    moves: List[ReorgMove] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    conflicts: List[ReorgConflict] = field(default_factory=list)
    # Cards the engine refuses to auto-route (Phase 0 — findings #1 #15 #16
    # #17 #23 #31). Each item is a dict (see _make_review_item). Swift surfaces
    # these and requires explicit user assignment before they can be moved.
    needs_review: List[dict] = field(default_factory=list)
    # Destination collisions blocked from execution (duplicate_card / cross_type).
    # The colliding moves are excluded from .moves; entries describe what was
    # blocked so the UI can ask the user to disambiguate (finding #23).
    blocked: List[dict] = field(default_factory=list)
    # Cards whose clip-filename date is far (> 90 days) from the dated shoot
    # folder they sit in — likely a reset camera clock. Each entry: source,
    # card_id, camera_label, detected_date, suggested_date, reason. Advisory:
    # the clip date still wins until the user sets a date override.
    date_warnings: List[dict] = field(default_factory=list)
    # Video/audio/photo folders already at their planned destination (a re-run
    # on an organized tree) — skipped, not moved and not blocked.
    already_organized_count: int = 0

    def to_dict(self) -> dict:
        return {
            "job_name": self.job_name,
            "root_path": self.root_path,
            "scan_path": self.scan_path,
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
            "conflicts": [
                {
                    "move_indices": c.move_indices,
                    "destination": c.destination,
                    "conflict_type": c.conflict_type,
                }
                for c in self.conflicts
            ],
            "needs_review": self.needs_review,
            "blocked": self.blocked,
            "date_warnings": self.date_warnings,
            "already_organized_count": self.already_organized_count,
        }


@dataclass
class PreflightResult:
    """Result of pre-flight validation."""
    ok: bool = True
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    disk_space_needed_gb: float = 0
    disk_space_available_gb: float = 0
    estimated_render_time_min: float = 0
    skipped_cards: List[dict] = field(default_factory=list)  # Cards skipped due to complete proxies
    # The insufficient-space error, also in `errors`. Kept separately so the app
    # can recompute it when the output profile (and so the estimate) changes.
    space_error: Optional[str] = None
    clips_to_render: int = 0     # clips without a usable proxy
    clips_proxied: int = 0       # clips that already have one

    def add_warning(self, msg: str):
        self.warnings.append(msg)

    def add_error(self, msg: str):
        self.errors.append(msg)
        self.ok = False


# Ecosystem camera_type emitted by detectors.AppleDetector for iPhone/iPad
# recordings. Such folders are "cardless" (no DCIM/reel structure), so their
# proxy routing is keyed on the DEVICE label rather than on the folder name.
APPLE_DEVICE_ECOSYSTEM = "Apple"


@dataclass
class RenderPlan:
    """What a render will do, decided at render start (prepare_render)."""
    specs: List[TimelineSpec]
    clips_to_render: int
    clips_already_done: int
    unusable_removed: int
    cards_complete: int
