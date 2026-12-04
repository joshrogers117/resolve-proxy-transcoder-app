#!/usr/bin/env python3
"""
JSON-RPC bridge between the Swift app and the Python proxy transcode engine.

Reads one JSON object per line from stdin, dispatches to the appropriate
function, and writes one JSON response per line to stdout.

Protocol:
  → {"id": 1, "method": "ping", "params": {}}
  ← {"id": 1, "result": "pong"}

  → {"id": 2, "method": "scan", "params": {"path": "/Volumes/Master/20260305"}}
  ← {"id": 2, "result": {"cards": [...]}}

  For streaming methods (render), progress is sent as:
  ← {"id": 3, "progress": {"pct": 47, "message": "Rendering..."}}
  ...followed by the final result:
  ← {"id": 3, "result": {...}}

  ← {"id": N, "error": {"code": -1, "message": "..."}}

Threading: The main loop reads stdin sequentially. When a long-running method
(render) is active, incoming requests for "cancel" and "check_resolve" are
handled on a separate thread so they aren't blocked.
"""

import os
import sys
import copy
import json
import atexit
import signal
import logging
import importlib
import threading
from pathlib import Path
from typing import Optional

# Redirect all Python logging to stderr AND a debug log file
logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("bridge")

# Also write to a file for debugging, in the standard macOS logs folder
# (Console.app shows it under ~/Library/Logs). Non-fatal: if the folder can't
# be made or written, stderr logging still works. The app can open it via the
# get_log_path method.
# Appended and rotated (L5): restarting the bridge after a crash must never
# erase the log that explains the crash. PROXY_TRANSCODER_LOG_PATH overrides
# the location; under unittest (bridge imported, not run) the real log file is
# never opened unless that variable asks for one.
_debug_log_path = (os.environ.get("PROXY_TRANSCODER_LOG_PATH")
                   or os.path.expanduser("~/Library/Logs/ProxyTranscoder/bridge.log"))
_LOG_MAX_BYTES = 2 * 1024 * 1024
_LOG_BACKUP_COUNT = 2


def _running_under_unittest() -> bool:
    return __name__ != "__main__" and "unittest" in sys.modules


def _open_debug_log(path):
    """Attach a rotating, appending file handler for `path`. Non-fatal."""
    try:
        from logging.handlers import RotatingFileHandler
        parent = os.path.dirname(path)
        if parent:  # a bare filename logs into the current directory
            os.makedirs(parent, exist_ok=True)
        handler = RotatingFileHandler(path, mode='a', maxBytes=_LOG_MAX_BYTES,
                                      backupCount=_LOG_BACKUP_COUNT)
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logging.getLogger().addHandler(handler)
        return handler
    except OSError:
        return None  # Logs folder unwritable — stderr logging still works


_file_handler = None
if os.environ.get("PROXY_TRANSCODER_LOG_PATH") or not _running_under_unittest():
    _file_handler = _open_debug_log(_debug_log_path)

# Import the transcode module from the same directory
SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

try:
    proxy_mod = importlib.import_module("resolve_proxy_transcode")
    scan_input_folder = proxy_mod.scan_input_folder
    setup_resolve_env = proxy_mod.setup_resolve_env
    connect_to_resolve = proxy_mod.connect_to_resolve
    read_clip_properties = proxy_mod.read_clip_properties
    run_preflight_checks = proxy_mod.run_preflight_checks
    build_timeline_specs = proxy_mod.build_timeline_specs
    render_proxies = proxy_mod.render_proxies
    _post_render_cleanup = proxy_mod._post_render_cleanup
    detect_job_name = proxy_mod.detect_job_name
    build_reorganize_plan = proxy_mod.build_reorganize_plan
    execute_reorganize = proxy_mod.execute_reorganize
    undo_reorganize = proxy_mod.undo_reorganize
    apply_card_assignments = proxy_mod.apply_card_assignments
    ReorgPlan = proxy_mod.ReorgPlan
    ReorgMove = proxy_mod.ReorgMove
    log.info("Loaded resolve_proxy_transcode module")
except ImportError as e:
    log.error(f"Failed to import resolve_proxy_transcode: {e}")
    proxy_mod = None

try:
    profiles_mod = importlib.import_module("output_profiles")
except ImportError as e:
    log.error(f"Failed to import output_profiles: {e}")
    profiles_mod = None

# Persistent state between commands
_state = {
    "cards_raw": [],
    "output_path": "",
    "resolve": None,
}

# Lock for stdout writes (progress callbacks come from render thread)
_stdout_lock = threading.Lock()

# Flag to signal render cancellation
_cancel_render = threading.Event()

# Flag to signal reorganize cancellation (checked between moves, never mid-rename)
_cancel_reorg = threading.Event()

# Flag indicating a render/reorg is in progress
_streaming_active = threading.Event()

# Reference to the in-flight reorganize thread (non-daemon) so signal/atexit
# teardown can join it before the interpreter exits (H1).
_reorg_thread = None

# Set once teardown has run so we don't double-join / re-handle.
_teardown_done = threading.Event()


# Set once stdout is gone (the app quit or crashed): later writes are dropped
# instead of raising in a worker thread mid-cleanup (H2), so a render can still
# finish its post-render cleanup (staging folders) after the UI goes away.
_stdout_closed = threading.Event()


def _write_json(obj):
    """Thread-safe JSON line write to stdout. Returns False (and logs once)
    when stdout is closed; never raises for a broken pipe."""
    line = json.dumps(obj) + "\n"
    with _stdout_lock:
        if _stdout_closed.is_set():
            return False
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except (BrokenPipeError, ValueError, OSError) as e:
            _stdout_closed.set()
            log.warning(f"stdout closed ({e}); dropping further JSON output")
            return False
    return True


def _make_progress_callback(req_id, verb):
    """Create a streaming progress callback that writes JSON progress lines."""
    def callback(info):
        pct = int((info["step"] / info["total"]) * 100) if info["total"] > 0 else 100
        _write_json({
            "id": req_id,
            "progress": {
                "pct": pct,
                "message": f"{verb} {info['source']}",
                "step": info["step"],
                "total": info["total"],
                "media_type": info["media_type"],
            },
        })
    return callback


def _serialize_detection(detection):
    """Convert CameraDetectionResult to JSON-safe dict."""
    if detection is None:
        return None
    return {
        "confidence": detection.confidence,
        "camera_type": detection.camera_type,
        "camera_label": detection.camera_label,
        "evidence": [
            {"method": e.method, "source": e.source, "confidence": e.confidence}
            for e in (detection.evidence or [])
        ],
        "candidates": [
            {"camera_type": ct, "camera_label": cl}
            for ct, cl in (detection.candidates or [])
        ],
        "conflict_reason": getattr(detection, "conflict_reason", None),
        "media_kind": getattr(detection, "media_kind", "video"),
    }


_GENERIC_LABEL_MAP = {
    "Canon_MXF": "Canon Cinema",
    "Canon_CRM": "Canon Cinema",
    "Canon_MP4": "Canon",
    "ARRI": "ARRI Camera",
    "Sony": "Sony Camera",
    "RED": "RED Camera",
    "Blackmagic": "Blackmagic Camera",
    "DJI": "DJI Camera",
    "Panasonic": "Panasonic Camera",
    "GoPro": "GoPro Camera",
    "Nikon": "Nikon Camera",
    "Atomos": "Atomos Recorder",
    "Fujifilm": "Fujifilm Camera",
    "Insta360": "Insta360 Camera",
}


def _friendly_label(label: Optional[str], fallback: Optional[str] = None) -> str:
    """Map ecosystem codes to human-readable names so the UI never shows
    internal identifiers like 'Canon_MXF' or bare 'Sony'."""
    if label and label not in _GENERIC_LABEL_MAP:
        return label
    if label in _GENERIC_LABEL_MAP:
        return _GENERIC_LABEL_MAP[label]
    if fallback and fallback not in _GENERIC_LABEL_MAP:
        return fallback
    if fallback in _GENERIC_LABEL_MAP:
        return _GENERIC_LABEL_MAP[fallback]
    return "Unknown"


def serialize_card(card):
    """Convert CardInfo to JSON-safe dict.

    UI-facing contract (Phase 5): in addition to the long-standing keys, every
    card carries `source` — the card's source folder path, the STABLE KEY the UI
    uses when submitting a camera assignment (it equals card_path / the "source"
    field in plan.needs_review/blocked items). `candidates` mirrors
    `review_candidates` under the documented contract name. Existing keys are
    preserved (added, never renamed) so current Swift decoding is unaffected.
    """
    label = _friendly_label(card.camera_label, card.camera_type)
    candidates = [
        {"camera_type": ct, "camera_label": cl}
        for ct, cl in (getattr(card, "candidates", []) or [])
    ]
    return {
        "card_id": card.card_id,
        "card_path": str(card.card_folder),
        # Stable assignment key (== plan needs_review/blocked "source").
        "source": str(card.card_folder),
        "camera_type": card.camera_type,
        "camera_label": label,
        "clip_count": len(card.clips),
        "already_proxied": getattr(card, "already_proxied", False),
        "proxied_count": getattr(card, "proxied_count", 0),
        # Detection evidence (Phase 1)
        "detection": _serialize_detection(getattr(card, "detection", None)),
        # Card identity collision tracking (Phase 2)
        "offload_index": getattr(card, "offload_index", None),
        "collision_warning": getattr(card, "collision_warning", None),
        # Proxy status (Phase 3): "none", "partial", "complete"
        "proxy_status": getattr(card, "proxy_status", "none"),
        "proxy_folder": getattr(card, "proxy_folder", None),
        "proxy_bad_count": getattr(card, "proxy_bad_count", 0),
        "proxy_conflict_count": getattr(card, "proxy_conflict_count", 0),
        # Needs-review safety gate (Phase 0 — findings #1 #15 #16 #17 #23 #31)
        "needs_review": getattr(card, "needs_review", False),
        "review_reason": getattr(card, "review_reason", ""),
        "suggested_label": _friendly_label(
            getattr(card, "suggested_label", "") or card.camera_label, card.camera_type
        ),
        "review_candidates": candidates,
        # Documented contract alias for review_candidates (Phase 5).
        "candidates": candidates,
        "clips": [
            {
                "filename": c.filename,
                "path": str(c.path),
                "extension": c.extension,
                "resolution": f"{c.width}x{c.height}" if c.width else None,
                "fps": c.fps,
                "audio_channels": c.audio_channels,
                "codec": c.codec,
                "duration_sec": c.duration_sec,
                # "ok" | "bad" | "missing", and why a "bad" proxy is unusable
                "proxy_state": getattr(c, "proxy_state", "missing"),
                "proxy_problem": getattr(c, "proxy_problem", None),
                "proxy_conflict": getattr(c, "proxy_conflict", False),
            }
            for c in card.clips
        ],
    }


def serialize_render_result(r):
    """Convert RenderResult to JSON-safe dict."""
    return {
        "timeline_name": r.timeline_name,
        "card_id": r.card_id,
        "camera_label": _friendly_label(r.camera_label),
        "output_dir": str(r.output_dir) if r.output_dir else None,
        "source_clip_count": r.source_clip_count,
        "output_clip_count": r.output_clip_count,
        "success": r.success,
        "error": r.error,
        "warnings": list(getattr(r, "warnings", []) or []),
        # Clips whose proxy is missing or failed verification ("file: problem").
        "failed_clips": list(getattr(r, "failed_clips", []) or []),
    }


def handle_ping(params):
    return "pong"


def handle_get_log_path(params):
    """Where the bridge's debug log is written (for "Open Bridge Log")."""
    return {"path": _debug_log_path}


def handle_scan(params):
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    path = params.get("path")
    if not path:
        raise ValueError("Missing required parameter: path")

    if not os.path.isdir(path):
        raise FileNotFoundError(f"Directory does not exist: {path}")

    cards = scan_input_folder(path)
    _state["cards_raw"] = cards
    # A new scan starts a new job: forget the previous destination, selection,
    # preflight and reorganize plan/assignments, so nothing from the last
    # folder (its custom output, its card choices) leaks into this one.
    # (The Resolve clip-property cache is kept: it is keyed on each file's
    # path, mtime and size, so it stays valid across scans.)
    _state["scan_path"] = path
    _state["source_path"] = path
    _state["output_path"] = ""
    _state["output_mode"] = "sibling"
    _state["output_base"] = ""
    _state["available_gb"] = 0.0
    _state["selected_sources"] = None
    _state["force_rerender"] = False
    _state["preflight_done"] = False
    _state["reorg_assignments"] = None
    _state["reorg_plan"] = None
    _state["reorg_folder_template"] = None
    return {
        "cards": [serialize_card(c) for c in cards],
        # Camera-written proxies the scan recognized and left out (only
        # originals are transcoded) — shown so the skip is never silent.
        "in_camera_proxies": proxy_mod.get_scan_in_camera_proxies(),
    }


def _cached_resolve_version():
    """Version string of the already-connected Resolve, or None when there is
    no connection or it no longer answers (Resolve quit / restarted)."""
    resolve = _state.get("resolve")
    if not resolve:
        return None
    try:
        version = resolve.GetVersionString()
    except Exception as e:
        log.info(f"Cached Resolve connection stopped answering: {e}")
        return None
    return version or None


def _set_resolve(resolve):
    """Remember the Resolve connection. Losing or replacing it drops the cached
    render formats/codecs and cached version string."""
    if resolve is None or resolve is not _state.get("resolve"):
        _state.pop("render_options_cache", None)
        _state.pop("resolve_version", None)
    _state["resolve"] = resolve


def handle_check_resolve(params):
    """Check if DaVinci Resolve is running and connectable.

    Polled every 5 s by the app: when a connection is already held and still
    answers GetVersionString(), that is the whole check (no env setup, no
    reconnect). Otherwise reconnect from scratch."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    version = _cached_resolve_version()
    if version:
        _state["resolve_version"] = version
        return {"connected": True, "version": version}

    setup_resolve_env()
    resolve = connect_to_resolve()
    if resolve:
        _set_resolve(resolve)
        version = resolve.GetVersionString()
        return {"connected": True, "version": version}
    else:
        _set_resolve(None)
        return {"connected": False, "version": None}


def _live_resolve():
    """The held Resolve connection when it still answers, else a fresh
    connect_to_resolve() (remembered), else None."""
    if _cached_resolve_version():
        return _state["resolve"]
    setup_resolve_env()
    resolve = connect_to_resolve()
    _set_resolve(resolve or None)
    return resolve


def _current_project(resolve):
    """Resolve's open project (for render-format queries), or None."""
    if not resolve:
        return None
    try:
        return resolve.GetProjectManager().GetCurrentProject()
    except Exception as e:
        log.warning(f"Could not get Resolve's current project: {e}")
        return None


class _CachedRenderOptions:
    """Stands in for a Resolve project in the codec checks: GetRenderFormats()
    and GetRenderCodecs(fmt) answers are kept in _state["render_options_cache"]
    keyed by (Resolve version, project name), so a card toggle, profile switch
    or the profile editor doesn't repeat that IPC. The cache is dropped when
    the Resolve connection is lost or replaced, and misses when the version or
    open project changes. Only non-empty answers are cached; an exception or an
    empty answer (Resolve busy) is passed through exactly as the project gave
    it, so check_profile reports the same unverified/error status."""

    def __init__(self, project, key):
        self._project = project
        cache = _state.get("render_options_cache")
        if not cache or cache.get("key") != key:
            cache = {"key": key, "formats": None, "codecs": {}}
            _state["render_options_cache"] = cache
        self._cache = cache

    def GetRenderFormats(self):
        formats = self._cache["formats"]
        if formats is None:
            formats = self._project.GetRenderFormats()
            if formats:
                self._cache["formats"] = formats
        return formats

    def GetRenderCodecs(self, fmt):
        codecs = self._cache["codecs"].get(fmt)
        if codecs is None:
            codecs = self._project.GetRenderCodecs(fmt)
            if codecs:
                self._cache["codecs"][fmt] = codecs
        return codecs


def _render_options_project(resolve):
    """_current_project(resolve) wrapped in the render-options cache, or None
    when there is no project (same None the plain lookup gives). Falls back to
    the bare project if the cache key can't be read."""
    project = _current_project(resolve)
    if project is None:
        return None
    try:
        held = resolve is _state.get("resolve")
        version = _state.get("resolve_version") if held else None
        if not version:
            version = resolve.GetVersionString()
            if held and version:
                _state["resolve_version"] = version
        key = (version, project.GetName())
    except Exception as e:
        log.info(f"Render options cache skipped: {e}")
        return project
    if not key[0] or not key[1]:
        return project
    return _CachedRenderOptions(project, key)


def _profile_param(params):
    """The output profile from params["output_profile"] (id, object, or absent
    for the default H.264 profile). Raises ProfileError if it's invalid."""
    if profiles_mod is None:
        raise RuntimeError("output_profiles module not loaded")
    return profiles_mod.profile_from_param(params.get("output_profile"))


def _selection_from_state():
    """(selected_sources, force_rerender) remembered from the last preflight /
    refresh_destination, so later calls estimate and render the same set."""
    return _state.get("selected_sources"), bool(_state.get("force_rerender", False))


def _selection_params(params, remembered=False):
    """(selected_sources, force_rerender) from params; selected_sources=None
    means every card. A missing key means "all cards" / no force, except with
    remembered=True (render), where it falls back to what the last preflight /
    refresh_destination used, so render does what preflight showed."""
    if "selected_sources" in params or not remembered:
        selected = params.get("selected_sources")
    else:
        selected = _state.get("selected_sources")
    if selected is not None:
        if not isinstance(selected, (list, tuple)) or \
                not all(isinstance(p, str) for p in selected):
            raise ValueError("selected_sources must be a list of card source paths")
        selected = list(selected)
    if "force_rerender" in params or not remembered:
        force = bool(params.get("force_rerender", False))
    else:
        force = bool(_state.get("force_rerender", False))
    return selected, force


def _output_routing(params, output_path):
    """(output_mode, output_base) from params; the custom path doubles as the
    base when output_base wasn't sent (what Swift has always done)."""
    output_mode = params.get("output_mode", "sibling")
    output_base = params.get("output_base", "")
    if output_mode == "custom_root" and not output_base:
        output_base = output_path
    return output_mode, output_base


def _effective_output_path(params, cards, fallback=""):
    """The output path to check/use. In sibling mode a stale custom path (the
    app re-sends the last preflight's output_path) is ignored: the proxies go
    beside the originals, so the check runs there (M7)."""
    if params.get("output_mode", "sibling") != "custom_root":
        return str(Path(cards[0].card_folder).parent)
    return params.get("output_path") or fallback or str(Path(cards[0].card_folder).parent)


def _source_path(cards):
    """The folder the user scanned (proxy-dir walks never go above it); the
    first card's parent only when no scan recorded one."""
    return _state.get("scan_path") or str(Path(cards[0].card_folder).parent)


def _render_counts(cards, selected_sources, force_rerender):
    """clips_to_render / clips_proxied / skipped_cards for the current proxy
    states, the same numbers preflight reports (selection and force apply)."""
    is_selected = proxy_mod.selected_card_filter(selected_sources)
    chosen = [card for card in cards if is_selected(card)]
    skipped = []
    if not force_rerender:
        skipped = [{
            "card_id": card.card_id,
            "camera_label": _friendly_label(card.camera_label),
            "clip_count": card.clip_count,
            "reason": "All clips already proxied",
        } for card in chosen if card.proxy_status == "complete"]
    return {
        "clips_to_render": len(_clips_to_estimate(cards, selected_sources, force_rerender)),
        "clips_proxied": sum(card.proxied_count for card in chosen),
        "skipped_cards": skipped,
    }


def _clips_to_estimate(cards, selected_sources, force_rerender):
    is_selected = proxy_mod.selected_card_filter(selected_sources)
    return [c for card in cards if is_selected(card) for c in card.clips
            if proxy_mod.clip_will_render(c, force_rerender)]


def _profile_check_and_estimate(profile, resolve):
    """(profile_check, estimated_gb, space_error) for the cards preflight left
    to render. Shared by preflight and check_output_profile.

    Proxy states are re-detected (read-only) for THIS profile at preflight's
    destination, so a profile that names proxies differently (prefix/suffix)
    estimates the clips it would actually render. The remembered card
    selection / force_rerender apply."""
    cards = _state.get("cards_raw", [])
    if cards and _state.get("preflight_done"):
        try:
            proxy_mod._detect_existing_proxies(
                cards, Path(_source_path(cards)),
                _state.get("output_mode", "sibling"), _state.get("output_base", ""),
                profile=profile, scan_root=_state.get("scan_path"))
        except Exception as e:
            log.warning(f"Could not re-check existing proxies for this profile: {e}")
    selected, force = _selection_from_state()
    clips = _clips_to_estimate(cards, selected, force)
    estimated = profiles_mod.estimate_output_gb(profile, clips)
    available = _state.get("available_gb", 0.0)
    space_error = proxy_mod.disk_space_error(estimated, available)
    check = profiles_mod.check_profile(_render_options_project(resolve), profile)
    return check, estimated, space_error


# ---------------------------------------------------------------------------
# Resolve clip-property cache (preflight)
# ---------------------------------------------------------------------------
# Importing clips into a temp Resolve project is the slow part of preflight.
# What Resolve read for a clip is cached per (path, mtime_ns, size), so a
# re-run of preflight (new scan of the same drive, destination change, ...)
# only imports clips that are new or changed on disk.

_CACHED_CLIP_FIELDS = ("width", "height", "fps", "audio_channels",
                       "duration_sec", "codec", "camera_type")


def _clip_cache_key(clip):
    try:
        st = os.stat(clip.path)
    except OSError:
        return None
    return (str(clip.path), st.st_mtime_ns, st.st_size)


def _read_clip_properties_cached(resolve, clips):
    """read_clip_properties for the clips not already cached; cached ones get
    their stored values. Mutates and returns the same clip objects in order."""
    cache = _state.setdefault("clip_props_cache", {})
    keys = {id(c): _clip_cache_key(c) for c in clips}
    uncached = []
    for clip in clips:
        entry = cache.get(keys[id(clip)]) if keys[id(clip)] else None
        if entry is None:
            uncached.append(clip)
            continue
        for attr in _CACHED_CLIP_FIELDS:
            if entry[attr] is not None:
                setattr(clip, attr, entry[attr])
        if entry["detection"] is not None:
            clip.detection = copy.deepcopy(entry["detection"])
        clip.resolve_props_read = True
    if uncached:
        log.info(f"Reading {len(uncached)} clip(s) in Resolve "
                 f"({len(clips) - len(uncached)} cached)")
        read_clip_properties(resolve, uncached)
        for clip in uncached:
            key = keys[id(clip)]
            # Only cache clips Resolve actually matched; a failed import is
            # retried on the next preflight.
            if key and getattr(clip, "resolve_props_read", False):
                entry = {attr: getattr(clip, attr) for attr in _CACHED_CLIP_FIELDS}
                entry["detection"] = copy.deepcopy(clip.detection)
                cache[key] = entry
    else:
        log.info(f"All {len(clips)} clip(s) cached — Resolve import skipped")
    return clips


def _read_unread_clip_props(resolve, cards, selected_sources):
    """Resolve clip properties for the selected cards' clips that no
    preflight has read yet (clip.resolve_props_read False). Never raises: a
    failed read leaves the scan-time values in place."""
    if not resolve:
        return []
    is_selected = proxy_mod.selected_card_filter(selected_sources)
    unread = [clip for card in cards if is_selected(card)
              for clip in card.clips if not getattr(clip, "resolve_props_read", False)]
    if not unread:
        return []
    try:
        _read_clip_properties_cached(resolve, unread)
    except Exception as e:
        log.warning(f"Reading clip properties before render failed: {e}")
    return unread


def _build_preflight_response(cards, pf, profile_check, output_path,
                              selected_sources, force_rerender):
    """The preflight result dict (shared by preflight and refresh_destination
    so Swift can drop either straight into its preflight result)."""
    general_errors = [e for e in pf.errors if e != pf.space_error]

    # Build camera summary — always use the friendly model label so generic
    # ecosystem codes ("Canon_MXF", "Sony", "ARRI") never reach the UI.
    camera_summary = {}
    total_clips = 0
    for c in cards:
        count = len(c.clips)
        total_clips += count
        cam = _friendly_label(c.camera_label, c.camera_type)
        camera_summary[cam] = camera_summary.get(cam, 0) + count

    return {
        # `errors` excludes the disk-space error and the profile check; both
        # depend on the output profile and are reported on their own so the
        # app can refresh them when the profile changes (check_output_profile).
        "passed": (not general_errors and not pf.space_error
                   and profile_check["status"] != "error"),
        "warnings": pf.warnings,
        "errors": general_errors,
        "space_error": pf.space_error,
        "profile_check": profile_check,
        "total_clips": total_clips,
        "clips_to_render": pf.clips_to_render,
        "clips_proxied": pf.clips_proxied,
        "total_cards": len(cards),
        "estimated_size_gb": round(pf.disk_space_needed_gb, 2),
        "available_size_gb": round(pf.disk_space_available_gb, 2),
        "camera_summary": camera_summary,
        "cards": [serialize_card(c) for c in cards],
        "output_path": output_path,
        "skipped_cards": [
            {**s, "camera_label": _friendly_label(s.get("camera_label"))}
            for s in getattr(pf, "skipped_cards", [])
        ],
        "selected_sources": selected_sources,
        "force_rerender": force_rerender,
    }


def _remember_preflight(pf, source_path, output_mode, output_base,
                        selected_sources, force_rerender):
    # run_preflight_checks only reads: every card stays in cards_raw, each clip
    # carrying proxy_state ("ok" ones won't render). Remember the free space,
    # destination and selection so check_output_profile / render match.
    _state["available_gb"] = pf.disk_space_available_gb
    _state["preflight_done"] = True
    _state["source_path"] = source_path
    _state["output_mode"] = output_mode
    _state["output_base"] = output_base
    _state["selected_sources"] = selected_sources
    _state["force_rerender"] = force_rerender


# Ecosystem types a Resolve-refined clip model may replace on its card.
_GENERIC_CARD_TYPES = (
    "Canon_MXF", "Canon_CRM", "Canon_MP4",
    "ARRI", "Sony", "RED", "Blackmagic",
    "DJI", "Panasonic", "GoPro", "Nikon", "Atomos",
    "Fujifilm", "Insta360",
)


def _refine_card_from_clips(card):
    """Refresh a card's camera_type/label from its clips' Resolve-refined
    models (mixed models flag review instead). Call on the card's DETECTED
    identity (restore_card_identity first); the caller snapshots it."""
    # Update card-level camera_type/label from the refined clip data.
    # Do NOT blindly trust clips[0]: if clips on this card refined to
    # DIFFERENT models, keep the ecosystem label and flag the card for
    # review (mixed-model) rather than mislabeling all footage with the
    # first clip's model (finding #17).
    if card.clips:
        refined_models = sorted({
            (c.camera_type or "").strip()
            for c in card.clips
            if (c.camera_type or "").strip()
        })
        if len(refined_models) > 1:
            # Clips disagree — refuse to auto-name the card by one model.
            card.needs_review = True
            card.review_reason = "mixed-model:" + "/".join(refined_models)
            card.suggested_label = card.camera_label or card.camera_type
            # Surface the distinct clip models as candidates for the UI.
            existing = {cl for _ct, cl in (card.candidates or [])}
            for m in refined_models:
                if m not in existing:
                    card.candidates.append((card.camera_type, m))
        else:
            refined_type = card.clips[0].camera_type
            # Only overwrite if current type is still generic.
            if refined_type and card.camera_type in _GENERIC_CARD_TYPES \
                    and refined_type != card.camera_type:
                card.camera_type = refined_type
                card.camera_label = refined_type
                # Propagate detection from first clip to card level
                if card.clips[0].detection:
                    card.detection = card.clips[0].detection
            # Re-evaluate the review gate with refined labels so a card
            # that is now confidently named clears review, and one that is
            # still generic stays flagged.
            proxy_mod._evaluate_card_review(card)


def handle_preflight(params):
    """Run preflight checks. Requires Resolve connection to read clip properties."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    # A bad profile doesn't stop preflight; it's reported as the profile check
    # (and blocks the render) so the user can pick another one in place.
    profile_error = None
    try:
        profile = _profile_param(params)
    except profiles_mod.ProfileError as e:
        profile_error = str(e)
        profile = profiles_mod.default_profile()

    cards = _state.get("cards_raw", [])
    if not cards:
        raise ValueError("No cards scanned yet. Run scan first.")

    selected_sources, force_rerender = _selection_params(params)

    # Sibling mode: beside the originals, whatever stale path was sent (M7).
    output_path = _effective_output_path(params, cards)

    _state["output_path"] = output_path

    # Output routing for proxy-STATUS detection (finding #49 residual). When the
    # user has chosen a custom destination at preflight, proxy status must be
    # checked against THAT folder, not the sibling default. Swift should send
    # output_mode ("sibling"|"custom_root") and, for custom_root, output_base
    # (== the custom destination path). Both optional; defaults preserve the
    # previous sibling behavior.
    output_mode, output_base = _output_routing(params, output_path)

    # Connect to Resolve
    setup_resolve_env()
    resolve = connect_to_resolve()
    if not resolve:
        raise ConnectionError("Cannot connect to DaVinci Resolve. Is it running?")
    _set_resolve(resolve)

    # Read clip properties via Resolve (cached per path/mtime/size, so clips
    # already read by an earlier preflight aren't imported again)
    all_clips = []
    for card in cards:
        all_clips.extend(card.clips)
    all_clips = _read_clip_properties_cached(resolve, all_clips)

    # Refine from the DETECTED identity, not an assigned one: user
    # assignments are re-applied below on top of the refreshed snapshot.
    for card in cards:
        proxy_mod.restore_card_identity(card)

    # Update cards with enriched clips and refresh card-level labels
    clip_idx = 0
    for card in cards:
        count = len(card.clips)
        card.clips = all_clips[clip_idx:clip_idx + count]
        clip_idx += count
        _refine_card_from_clips(card)
        # Resolve's refinement is now the identity assignments restore to.
        proxy_mod.snapshot_card_identity(card)
    if "assignments" in params:
        _state["reorg_assignments"] = params.get("assignments")
    if _state.get("reorg_assignments") is not None:
        proxy_mod.apply_card_assignments(cards, _state["reorg_assignments"])

    # Run preflight
    source_path = _source_path(cards)
    pf = run_preflight_checks(
        cards, output_path, source_path, 0,
        output_mode=output_mode, output_base=output_base,
        profile=profile,
        selected_sources=selected_sources, force_rerender=force_rerender,
        scan_root=_state.get("scan_path"),
    )
    _remember_preflight(pf, source_path, output_mode, output_base,
                        selected_sources, force_rerender)

    profile_check = profiles_mod.check_profile(_render_options_project(resolve), profile)
    if profile_error:
        profile_check["status"] = "error"
        profile_check["message"] = profile_error
    return _build_preflight_response(cards, pf, profile_check, output_path,
                                     selected_sources, force_rerender)


def handle_refresh_destination(params):
    """Fast re-check after the destination, output profile, card selection or
    force_rerender changes: proxy folders, existing-proxy states, disk space,
    size estimate and the codec check, computed locally from the scanned
    cards. No temp Resolve project and no media import (the codec check uses
    an already-connected Resolve if there is one). Returns the same shape as
    preflight."""
    if proxy_mod is None or profiles_mod is None:
        raise RuntimeError("Transcode module not loaded")
    cards = _state.get("cards_raw", [])
    if not cards:
        raise ValueError("No cards scanned yet. Run scan first.")

    profile_error = None
    try:
        profile = _profile_param(params)
    except profiles_mod.ProfileError as e:
        profile_error = str(e)
        profile = profiles_mod.default_profile()

    selected_sources, force_rerender = _selection_params(params)
    if "assignments" in params:
        _state["reorg_assignments"] = params.get("assignments")
        proxy_mod.apply_card_assignments(cards, _state["reorg_assignments"])
    output_path = _effective_output_path(params, cards, _state.get("output_path"))
    _state["output_path"] = output_path
    output_mode, output_base = _output_routing(params, output_path)

    source_path = _source_path(cards)
    pf = run_preflight_checks(
        cards, output_path, source_path, 0,
        output_mode=output_mode, output_base=output_base,
        profile=profile,
        selected_sources=selected_sources, force_rerender=force_rerender,
        scan_root=_state.get("scan_path"),
    )
    _remember_preflight(pf, source_path, output_mode, output_base,
                        selected_sources, force_rerender)

    profile_check = profiles_mod.check_profile(
        _render_options_project(_state.get("resolve")), profile)
    if profile_error:
        profile_check["status"] = "error"
        profile_check["message"] = profile_error
    return _build_preflight_response(cards, pf, profile_check, output_path,
                                     selected_sources, force_rerender)


def handle_render(params, req_id):
    """Start rendering. Streams progress as JSON lines, returns final result."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    cards = _state.get("cards_raw", [])
    if not cards:
        raise ValueError("No cards scanned. Run scan and preflight first.")

    if params.get("output_mode", "sibling") != "custom_root":
        output_path = _effective_output_path(params, cards)
    else:
        output_path = params.get("output_path", _state.get("output_path", ""))
    if not output_path:
        raise ValueError("No output path specified")

    # Apply user camera assignments (Phase 5) so render routes proxies into the
    # user-chosen Videos/{label}/ folder. Idempotent — safe even if already
    # applied during reorganize. Sanitization happens inside the engine.
    assignments = params.get("assignments")
    if assignments is None:
        assignments = _state.get("reorg_assignments")
    # Always applied: with none it restores each card's detected identity.
    proxy_mod.apply_card_assignments(cards, assignments)

    # _streaming_active is set, and _cancel_render cleared, by the main loop
    # BEFORE this thread starts (M5): a cancel that arrives before the worker
    # runs is never erased here.

    try:
        # Connect to Resolve
        setup_resolve_env()
        resolve = connect_to_resolve()
        if not resolve:
            raise ConnectionError("Cannot connect to DaVinci Resolve. Is it running?")
        # Remembered so handle_cancel can StopRendering() this Resolve (M10).
        _set_resolve(resolve)

        # Same base preflight used, so render detects/writes the same folders.
        output_mode, output_base = _output_routing(params, output_path)
        # Parse the profile before anything touches files.
        profile = _profile_param(params)
        # Which cards, and whether finished proxies are redone (defaults to
        # what the last preflight / refresh_destination used).
        selected_sources, force_rerender = _selection_params(params, remembered=True)
        # "new" (a Proxy_<timestamp> project per render) or "reuse" (one
        # "Proxy Transcoder" project).
        project_mode = params.get("project_mode") or "new"
        if project_mode not in proxy_mod.PROJECT_MODES:
            raise ValueError(f"Unknown project_mode: {project_mode!r}")

        # Start may be clicked before the background Resolve preflight read
        # the clips: read the selected cards' unread clips now, so timelines
        # and proxy verification use Resolve's fps / size / audio, not only
        # the scan-time header guesses.
        unread = _read_unread_clip_props(resolve, cards, selected_sources)
        if unread:
            # Same card-label refresh preflight does: a generic card whose
            # clips Resolve just named gets that model (on its DETECTED
            # identity; the assignments go back on top).
            read_ids = {id(c) for c in unread}
            for card in cards:
                if any(id(c) in read_ids for c in card.clips):
                    proxy_mod.restore_card_identity(card)
                    _refine_card_from_clips(card)
                    proxy_mod.snapshot_card_identity(card)
            proxy_mod.apply_card_assignments(cards, assignments)

        def cancelled_response(plan=None):
            log.info("Render cancelled before it started")
            return {
                "results": [],
                "cancelled": True,
                "profile_name": profile.name,
                "profile_summary": profiles_mod.describe(profile),
                "total_rendered": 0,
                "total_failed": 0,
                "clips_already_done": plan.clips_already_done if plan else 0,
                "unusable_removed": plan.unusable_removed if plan else 0,
            }

        # Cancelled while Resolve read the clips: nothing touched yet.
        if _cancel_render.is_set():
            return cancelled_response()

        # Resume: re-detect proxies now, replace only unusable ones, and build
        # timelines from the clips that still need a proxy.
        source_path = _source_path(cards)
        plan = proxy_mod.prepare_render(cards, source_path, output_mode, output_base,
                                        profile=profile,
                                        selected_sources=selected_sources,
                                        force_rerender=force_rerender,
                                        scan_root=_state.get("scan_path"))
        if _cancel_render.is_set():
            return cancelled_response(plan)
        specs = plan.specs
        if not specs:
            return {
                "results": [],
                "cancelled": False,
                "profile_name": profile.name,
                "profile_summary": profiles_mod.describe(profile),
                "total_rendered": 0,
                "total_failed": 0,
                "clips_already_done": plan.clips_already_done,
                "unusable_removed": plan.unusable_removed,
            }

        done_note = (f", {plan.clips_already_done} already done"
                     if plan.clips_already_done else "")
        # Send initial progress
        _write_json({
            "id": req_id,
            "progress": {
                "pct": 0,
                "message": (f"Starting render: {plan.clips_to_render} clips in "
                            f"{len(specs)} timeline(s){done_note}"),
                "timelines": [
                    {
                        "name": s.timeline_name,
                        "camera_label": s.camera_label,
                        "clip_count": len(s.clips),
                        "resolution": f"{s.width}x{s.height}",
                        "fps": s.fps,
                    }
                    for s in specs
                ],
            },
        })

        def progress_callback(pct, msg, job_details=None, eta_seconds=None):
            if _cancel_render.is_set():
                return
            progress_data = {"pct": pct, "message": msg}
            if job_details is not None:
                progress_data["jobs"] = job_details
            if eta_seconds is not None:
                progress_data["eta_seconds"] = round(eta_seconds)
            _write_json({
                "id": req_id,
                "progress": progress_data,
            })

        # Render — pass output_mode for alternate destination support
        results = render_proxies(
            resolve, specs, output_path,
            auto_render=True,
            progress_callback=progress_callback,
            output_mode=output_mode,
            profile=profile,
            project_mode=project_mode,
            # Staged + verified + atomically swapped in, so a failed re-render
            # never truncates a good proxy and an old one can't pass as new.
            force_rerender=force_rerender,
            # Checked right before StartRendering: a cancel while timelines
            # were being built never starts Resolve's render.
            cancel_check=_cancel_render.is_set,
        )
        if _cancel_render.is_set() and not any(r.output_clip_count for r in results):
            response = cancelled_response(plan)
            response["results"] = [serialize_render_result(r) for r in results]
            return response

        # Results already have post-render cleanup applied by render_proxies()
        total_rendered = sum(r.output_clip_count for r in results)
        total_failed = sum(
            r.source_clip_count - r.output_clip_count
            for r in results
        )

        return {
            "results": [serialize_render_result(r) for r in results],
            # Always sent (L4): a cancel after some clips finished still says so.
            "cancelled": _cancel_render.is_set(),
            "profile_name": profile.name,
            "profile_summary": profiles_mod.describe(profile),
            "total_rendered": total_rendered,
            "total_failed": total_failed,
            "clips_already_done": plan.clips_already_done,
            "unusable_removed": plan.unusable_removed,
        }
    finally:
        # _streaming_active is cleared by _run_streaming before the reply (H1).
        pass


def handle_detect_job_name(params):
    """Detect job name from the input path."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    path = params.get("path")
    if not path:
        raise ValueError("Missing required parameter: path")

    return {"job_name": detect_job_name(path)}


def handle_reorganize_plan(params):
    """Build a reorganization plan from scan results."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    cards = _state.get("cards_raw", [])
    path = params.get("path")
    if not path:
        raise ValueError("Missing required parameter: path")

    if not cards:
        # Run a scan first if needed
        cards = scan_input_folder(path)
        _state["cards_raw"] = cards

    job_name = params.get("job_name") or None
    # User camera assignments (Phase 5): keyed by card source folder path. Applied
    # to the cards before routing so assigned needs_review cards become moves and
    # any new collision is still caught. Persisted so reorganize_execute rebuilds
    # the SAME plan when it has to (e.g. job_name change at execute time).
    assignments = params.get("assignments")
    # Destination layout (standard | date_only | camera_first). Validated
    # before anything is planned; remembered so execute rebuilds the same one.
    folder_template = proxy_mod.validate_folder_template(params.get("folder_template"))
    _state["reorg_assignments"] = assignments
    _state["reorg_folder_template"] = folder_template
    plan = build_reorganize_plan(
        path, cards, job_name=job_name, assignments=assignments,
        folder_template=folder_template,
    )
    _state["reorg_plan"] = plan
    result = plan.to_dict()
    result["folder_template"] = folder_template
    return result


def handle_reorganize_execute(params, req_id):
    """Execute a reorganization plan. Streams progress."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    plan = _state.get("reorg_plan")
    if not plan:
        raise ValueError("No reorganization plan built. Run reorganize_plan first.")

    # Allow overriding job name at execution time.
    job_name = params.get("job_name")
    # Assignments may be re-sent at execute; otherwise reuse the ones from the
    # plan step so the rebuilt plan is identical to what the user reviewed.
    previewed_assignments = _state.get("reorg_assignments")
    assignments = params.get("assignments") if "assignments" in params else None
    assignments_changed = (
        "assignments" in params
        and proxy_mod._normalize_assignments(assignments)
        != proxy_mod._normalize_assignments(previewed_assignments))
    if not assignments_changed:
        assignments = previewed_assignments
    folder_template = _state.get("reorg_folder_template") or "standard"
    if params.get("folder_template") and params["folder_template"] != folder_template:
        # Executing a layout the user never previewed is refused.
        raise ValueError(
            f"folder_template {params['folder_template']!r} differs from the "
            f"previewed plan ({folder_template!r}). Rebuild the plan first.")
    job_changed = bool(job_name and job_name != plan.job_name)
    if job_changed or assignments_changed:
        # Rebuild the plan with the new job name / assignments. The rebuild can
        # change which cards are blocked/needs_review (different root or labels
        # → different destinations → different collisions), so we must NOT
        # silently execute a plan the user never saw (finding #74). If the
        # rebuilt plan has blocked or needs_review items — or, after an
        # assignment change, moves that differ from the previewed ones —
        # surface the NEW plan for re-review instead of executing.
        previewed_moves = [(m.source, m.destination) for m in plan.moves]
        cards = _state.get("cards_raw", [])
        path = params.get("path", plan.scan_path or str(Path(plan.root_path).parent))
        plan = build_reorganize_plan(
            path, cards, job_name=job_name or plan.job_name, assignments=assignments,
            folder_template=folder_template,
        )
        _state["reorg_plan"] = plan
        _state["reorg_assignments"] = assignments
        moves_changed = previewed_moves != [(m.source, m.destination) for m in plan.moves]
        if plan.needs_review or plan.blocked or (assignments_changed and moves_changed):
            # Streaming caller expects a final result on this id; return a
            # non-executing result that carries the rebuilt plan so the UI can
            # re-present it. _streaming_active is cleared in the finally below.
            return {
                "success": False,
                "executed": False,
                "moves_completed": 0,
                "total_moves": len(plan.moves),
                "errors": [],
                "log_path": None,
                "cancelled": False,
                "replan_required": True,
                "plan": plan.to_dict(),
            }

    total = len(plan.moves)
    _write_json({
        "id": req_id,
        "progress": {
            "pct": 0,
            "message": f"Starting reorganization: {total} folders to move",
            "step": 0,
            "total": total,
        },
    })

    # _cancel_reorg is cleared by the main loop before this thread starts (M5).
    try:
        result = execute_reorganize(
            plan,
            progress_callback=_make_progress_callback(req_id, "Moved"),
            cancel_event=_cancel_reorg,
        )
        return result
    finally:
        # _streaming_active is cleared by _run_streaming before the reply (H1).
        pass


def handle_reorganize_undo(params, req_id):
    """Undo a reorganization by reversing all moves from the log."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    log_path = params.get("log_path")
    if not log_path:
        raise ValueError("log_path is required")

    _write_json({
        "id": req_id,
        "progress": {
            "pct": 0,
            "message": "Starting undo...",
            "step": 0,
            "total": 0,
        },
    })

    try:
        result = undo_reorganize(log_path,
                                 progress_callback=_make_progress_callback(req_id, "Restored"),
                                 cancel_event=_cancel_reorg)
        return result
    finally:
        # _streaming_active is cleared by _run_streaming before the reply (H1).
        pass


def _summarize_reorg_log(log_file, log_data):
    """Build a detect_reorg_log summary, counting reversible moves across both
    the v2 (status=="done") and legacy v1 (action=="move") log shapes."""
    version = log_data.get("version", 1)
    if version >= 2:
        move_count = len([
            m for m in log_data.get("moves", [])
            if m.get("status") == "done"
        ])
    else:
        move_count = len([
            m for m in log_data.get("moves", [])
            if m.get("action") == "move"
        ])
    return {
        "found": True,
        "log_path": str(log_file),
        "job_name": log_data.get("job_name", ""),
        "timestamp": log_data.get("timestamp", ""),
        "status": log_data.get("status", "complete"),
        "version": version,
        "move_count": move_count,
    }


def handle_detect_reorg_log(params):
    """Search for a _reorganize_log.json in the given path."""
    path = params.get("path")
    if not path:
        raise ValueError("Missing required parameter: path")

    # Search for the log file — it lives inside the job name folder
    from pathlib import Path
    import json as _json
    input_dir = Path(path).resolve()
    for item in sorted(input_dir.iterdir()):
        if not item.is_dir() or item.name.startswith('.'):
            continue
        log_file = item / "_reorganize_log.json"
        if log_file.is_file():
            try:
                with open(log_file, 'r') as f:
                    log_data = _json.load(f)
                if log_data.get("undone"):
                    continue    # already fully undone (L3): nothing to offer
                return _summarize_reorg_log(log_file, log_data)
            except (OSError, _json.JSONDecodeError):
                pass
    # Also check the input dir itself
    log_file = input_dir / "_reorganize_log.json"
    if log_file.is_file():
        try:
            with open(log_file, 'r') as f:
                log_data = _json.load(f)
            if not log_data.get("undone"):
                return _summarize_reorg_log(log_file, log_data)
        except (OSError, _json.JSONDecodeError):
            pass
    return {"found": False}


def handle_check_output_profile(params):
    """Re-check a different output profile after preflight, without redoing it:
    the codec against this Resolve, plus the size estimate and disk-space
    check for the cards preflight left to render. Touches no files."""
    if proxy_mod is None or profiles_mod is None:
        raise RuntimeError("Transcode module not loaded")
    if not _state.get("preflight_done"):
        raise ValueError("Run preflight first.")
    try:
        profile = _profile_param(params)
    except profiles_mod.ProfileError as e:
        return {
            "profile_check": {"status": "error", "message": str(e)},
            "estimated_size_gb": None,
            "space_error": None,
        }
    resolve = _state.get("resolve")
    if not resolve:
        setup_resolve_env()
        resolve = connect_to_resolve()
        _set_resolve(resolve)
    check, estimated, space_error = _profile_check_and_estimate(profile, resolve)
    cards = _state.get("cards_raw", [])
    selected, force = _selection_from_state()
    # Proxy states were just re-detected for THIS profile (its prefix/suffix
    # names), so the counts can change with it: send them, never stale ones.
    return {
        "profile_check": check,
        "estimated_size_gb": round(estimated, 2),
        "space_error": space_error,
        **_render_counts(cards, selected, force),
        "cards": [serialize_card(c) for c in cards],
    }


def handle_output_profiles(params):
    """Built-in + saved output profiles and the saved selection."""
    if profiles_mod is None:
        raise RuntimeError("output_profiles module not loaded")
    return profiles_mod.load_profiles()


def handle_save_output_profiles(params):
    """Save the user's profiles (all-or-nothing) and the selected id."""
    if profiles_mod is None:
        raise RuntimeError("output_profiles module not loaded")
    return profiles_mod.save_profiles(
        params.get("profiles") or [], params.get("selected_id"))


def handle_render_options(params):
    """Formats a proxy may use and the codecs this Resolve offers for each,
    straight from Resolve, for the profile editor."""
    if proxy_mod is None or profiles_mod is None:
        raise RuntimeError("Transcode module not loaded")
    resolve = _live_resolve()
    if not resolve:
        raise ConnectionError("Open DaVinci Resolve to list its codecs.")
    project = _render_options_project(resolve)
    if project is None:
        raise ConnectionError("Open a project in DaVinci Resolve to list its codecs.")
    formats = profiles_mod.list_render_options(
        project.GetRenderFormats(), project.GetRenderCodecs)
    return {"formats": formats, "resolve_version": resolve.GetVersionString()}


def handle_cancel(params):
    """Signal render and reorganize cancellation.

    For reorg, execute_reorganize checks _cancel_reorg BETWEEN moves (never
    mid-rename) and flushes the durable log before honoring it (finding #22).
    """
    _cancel_render.set()
    _cancel_reorg.set()
    # Also try to stop Resolve rendering
    resolve = _state.get("resolve")
    if resolve:
        try:
            pm = resolve.GetProjectManager()
            project = pm.GetCurrentProject()
            if project and project.IsRenderingInProgress():
                project.StopRendering()
        except Exception as e:
            log.warning(f"Error stopping render: {e}")
    return {"cancelled": True}


def handle_cancel_reorganize(params):
    """Cancel only an in-flight reorganize/undo (between moves)."""
    _cancel_reorg.set()
    return {"cancelled": True}


# Methods that run synchronously on the main stdin loop
METHODS = {
    "ping": handle_ping,
    "get_log_path": handle_get_log_path,
    "scan": handle_scan,
    "preflight": handle_preflight,
    "refresh_destination": handle_refresh_destination,
    "detect_job_name": handle_detect_job_name,
    "detect_reorg_log": handle_detect_reorg_log,
    "reorganize_plan": handle_reorganize_plan,
    "check_output_profile": handle_check_output_profile,
    "output_profiles": handle_output_profiles,
    "save_output_profiles": handle_save_output_profiles,
    "render_options": handle_render_options,
}

# Methods that can be handled while a render is in progress (thread-safe)
INTERRUPT_METHODS = {
    "cancel": handle_cancel,
    "cancel_reorganize": handle_cancel_reorganize,
    "check_resolve": handle_check_resolve,
}

# Lightweight read-only methods also answered at once while streaming (H2).
# Everything else gets a busy error instead of blocking the stdin loop.
STREAMING_SAFE_METHODS = {"ping", "get_log_path", "output_profiles"}

BUSY_ERROR_CODE = -32000
BUSY_ERROR_MESSAGE = "Another operation is in progress"

# Streaming methods that send progress before the final result
STREAMING_METHODS = {
    "render": handle_render,
    "reorganize_execute": handle_reorganize_execute,
    "reorganize_undo": handle_reorganize_undo,
}


def process_request(request):
    """Process a single JSON-RPC request and return a response dict."""
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params", {})

    all_methods = {**METHODS, **INTERRUPT_METHODS, **STREAMING_METHODS}
    if method not in all_methods:
        return {"id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}}

    handler = all_methods[method]
    try:
        if method in STREAMING_METHODS:
            result = handler(params, req_id)
        else:
            result = handler(params)
        return {"id": req_id, "result": result}
    except Exception as e:
        log.exception(f"Error handling {method}")
        return {"id": req_id, "error": {"code": -1, "message": str(e)}}


def _graceful_teardown(timeout=30.0):
    """Cancel an in-flight reorganize and wait for it to finish, so the current
    move completes and the durable log is flushed before the process exits.

    Triggered by SIGTERM (the Swift side's proc.terminate() on app quit) and by
    atexit as a backstop. The durable transactional log already makes an
    abrupt kill recoverable; this makes a graceful quit actually graceful so the
    user is not left mid-reorg (H1). An active render is cancelled too
    (cancel flag + best-effort Resolve StopRendering) but not joined.
    """
    if _teardown_done.is_set():
        return
    _teardown_done.set()
    if _streaming_active.is_set():
        _cancel_render.set()
        _cancel_reorg.set()
        resolve = _state.get("resolve")
        if resolve is not None:
            try:
                project = resolve.GetProjectManager().GetCurrentProject()
                if project and project.IsRenderingInProgress():
                    project.StopRendering()
            except Exception as e:  # Resolve gone / API error — best effort
                log.warning(f"Teardown: could not stop Resolve render: {e}")
    t = _reorg_thread
    if t is not None and t.is_alive():
        log.info("Teardown: cancelling in-flight reorganize and joining thread...")
        _cancel_reorg.set()
        t.join(timeout)
        if t.is_alive():
            log.warning("Teardown: reorganize thread did not finish within timeout")
        else:
            log.info("Teardown: reorganize thread joined cleanly")


def _handle_sigterm(signum, frame):
    """SIGTERM handler — run graceful teardown then exit.

    Python's default SIGTERM handling terminates the process WITHOUT running
    finally/atexit, which would kill the reorg loop mid-move. Installing this
    handler lets the in-flight move complete and the log flush first.
    """
    log.info(f"Received signal {signum}; tearing down gracefully")
    _graceful_teardown()
    # Exiting normally lets atexit handlers run; the durable log is already
    # flushed by _graceful_teardown's join.
    sys.exit(0)


def _run_streaming(req):
    """Worker body for a streaming method. `_streaming_active` is cleared in
    `finally` (H1), so no early return (replan_required) or exception before a
    handler's own try can leave the bridge stuck "busy" forever. It is cleared
    BEFORE the reply is written, so a request Swift sends the moment it reads
    the reply (e.g. `scan` right after `reorganize_undo`) is never refused
    as busy."""
    try:
        response = process_request(req)
    finally:
        _streaming_active.clear()
    _write_json(response)


def _route_request(request):
    """Dispatch one parsed request from the stdin loop. Never blocks on a
    running streaming operation (H2): interrupt / read-only methods answer at
    once, other methods get a busy error. Returns the started thread when a
    streaming method was launched, else None."""
    global _reorg_thread
    method = request.get("method", "")
    req_id = request.get("id")

    if _streaming_active.is_set():
        if method in INTERRUPT_METHODS or method in STREAMING_SAFE_METHODS:
            _write_json(process_request(request))
        else:
            log.warning(f"Method '{method}' refused: a streaming operation is active")
            _write_json({"id": req_id, "error": {
                "code": BUSY_ERROR_CODE, "message": BUSY_ERROR_MESSAGE}})
        return None

    if method in STREAMING_METHODS:
        # Set BEFORE the thread starts (TOCTOU), and clear the cancel flags
        # HERE, not in the worker (M5): a cancel that arrives between now and
        # the worker's first line is then honored instead of erased.
        _streaming_active.set()
        _cancel_render.clear()
        _cancel_reorg.clear()
        # Reorganize moves IRREPLACEABLE original media via os.rename: run it
        # on a NON-daemon thread so an abrupt main-loop exit cannot tear it
        # down mid-move. Render is daemon (Resolve's StopRendering stops it).
        is_reorg = method in ("reorganize_execute", "reorganize_undo")
        t = threading.Thread(target=_run_streaming, args=(request,),
                             daemon=not is_reorg)
        if is_reorg:
            _reorg_thread = t
        try:
            t.start()
        except Exception:
            _streaming_active.clear()
            raise
        return t

    _write_json(process_request(request))
    return None


def main():

    log.info("Bridge started, waiting for commands...")

    # Install graceful-teardown hooks. SIGTERM is what Swift's proc.terminate()
    # sends on app quit; atexit is a backstop for any other normal exit path.
    try:
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except (ValueError, OSError):
        # signal.signal only works on the main thread / supported platforms.
        log.warning("Could not install SIGTERM handler")
    atexit.register(_graceful_teardown)

    streaming_thread = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as e:
            _write_json({"id": None, "error": {"code": -32700, "message": f"Parse error: {e}"}})
            continue
        started = _route_request(request)
        if started is not None:
            streaming_thread = started

    # Wait for any running streaming thread (reorg is non-daemon anyway)
    if streaming_thread and streaming_thread.is_alive():
        streaming_thread.join()

    log.info("Bridge stdin closed, exiting")


if __name__ == "__main__":
    main()
