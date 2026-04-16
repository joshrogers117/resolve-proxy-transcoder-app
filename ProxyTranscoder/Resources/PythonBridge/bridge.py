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
import json
import logging
import importlib
import threading
from pathlib import Path
from typing import Optional

# Redirect all Python logging to stderr AND a debug log file
logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("bridge")

# Also write to a file for debugging (non-fatal if path is unwritable)
try:
    _debug_log_path = os.path.expanduser("~/Desktop/proxy-transcoder-debug.log")
    _file_handler = logging.FileHandler(_debug_log_path, mode='w')
    _file_handler.setLevel(logging.DEBUG)
    _file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logging.getLogger().addHandler(_file_handler)
except OSError:
    pass  # Desktop unwritable — stderr logging still works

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
    ReorgPlan = proxy_mod.ReorgPlan
    ReorgMove = proxy_mod.ReorgMove
    log.info("Loaded resolve_proxy_transcode module")
except ImportError as e:
    log.error(f"Failed to import resolve_proxy_transcode: {e}")
    proxy_mod = None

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

# Flag indicating a render is in progress
_streaming_active = threading.Event()


def _write_json(obj):
    """Thread-safe JSON line write to stdout."""
    with _stdout_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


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
    """Convert CardInfo to JSON-safe dict."""
    label = _friendly_label(card.camera_label, card.camera_type)
    return {
        "card_id": card.card_id,
        "card_path": str(card.card_folder),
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
        "clips": [
            {
                "filename": c.filename,
                "path": str(c.path),
                "extension": c.extension,
                "resolution": f"{c.width}x{c.height}" if c.width else None,
                "fps": c.fps,
                "audio_channels": c.audio_channels,
                "codec": c.codec,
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
    }


def handle_ping(params):
    return "pong"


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
    return {"cards": [serialize_card(c) for c in cards]}


def handle_check_resolve(params):
    """Check if DaVinci Resolve is running and connectable."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    setup_resolve_env()
    resolve = connect_to_resolve()
    if resolve:
        _state["resolve"] = resolve
        version = resolve.GetVersionString()
        return {"connected": True, "version": version}
    else:
        _state["resolve"] = None
        return {"connected": False, "version": None}


def handle_preflight(params):
    """Run preflight checks. Requires Resolve connection to read clip properties."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    cards = _state.get("cards_raw", [])
    if not cards:
        raise ValueError("No cards scanned yet. Run scan first.")

    output_path = params.get("output_path", "")
    if not output_path:
        # Auto-derive: same parent as first card
        first_card_path = Path(cards[0].card_folder)
        output_path = str(first_card_path.parent)

    _state["output_path"] = output_path

    # Connect to Resolve
    setup_resolve_env()
    resolve = connect_to_resolve()
    if not resolve:
        raise ConnectionError("Cannot connect to DaVinci Resolve. Is it running?")
    _state["resolve"] = resolve

    # Read clip properties via Resolve
    all_clips = []
    for card in cards:
        all_clips.extend(card.clips)
    all_clips = read_clip_properties(resolve, all_clips)

    # Update cards with enriched clips and refresh card-level labels
    clip_idx = 0
    for card in cards:
        count = len(card.clips)
        card.clips = all_clips[clip_idx:clip_idx + count]
        clip_idx += count
        # Update card-level camera_type/label from the refined clip data
        if card.clips:
            refined_type = card.clips[0].camera_type
            # Only overwrite if current type is still a generic ecosystem classification
            if refined_type and card.camera_type in (
                "Canon_MXF", "Canon_CRM", "Canon_MP4",
                "ARRI", "Sony", "RED", "Blackmagic",
            ) and refined_type != card.camera_type:
                card.camera_type = refined_type
                card.camera_label = refined_type
                # Propagate detection from first clip to card level
                if card.clips[0].detection:
                    card.detection = card.clips[0].detection

    # Run preflight
    source_path = str(Path(cards[0].card_folder).parent)
    bitrate = 8000  # default for estimation
    pf = run_preflight_checks(cards, output_path, source_path, bitrate)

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
        "passed": pf.ok,
        "warnings": pf.warnings,
        "errors": pf.errors,
        "total_clips": total_clips,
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
    }


def handle_render(params, req_id):
    """Start rendering. Streams progress as JSON lines, returns final result."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    cards = _state.get("cards_raw", [])
    if not cards:
        raise ValueError("No cards scanned. Run scan and preflight first.")

    output_path = params.get("output_path", _state.get("output_path", ""))
    if not output_path:
        raise ValueError("No output path specified")

    _cancel_render.clear()
    # _streaming_active is set by the main loop before this thread starts

    try:
        # Connect to Resolve
        setup_resolve_env()
        resolve = connect_to_resolve()
        if not resolve:
            raise ConnectionError("Cannot connect to DaVinci Resolve. Is it running?")

        # Build timeline specs
        specs = build_timeline_specs(cards)
        if not specs:
            raise ValueError("No timeline specs could be built from scanned cards")

        # Send initial progress
        _write_json({
            "id": req_id,
            "progress": {
                "pct": 0,
                "message": f"Starting render: {len(specs)} timeline(s)",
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
        output_mode = params.get("output_mode", "sibling")
        results = render_proxies(
            resolve, specs, output_path,
            auto_render=True,
            progress_callback=progress_callback,
            output_mode=output_mode,
        )

        # Results already have post-render cleanup applied by render_proxies()
        total_rendered = sum(r.output_clip_count for r in results)
        total_failed = sum(
            r.source_clip_count - r.output_clip_count
            for r in results
        )

        return {
            "results": [serialize_render_result(r) for r in results],
            "total_rendered": total_rendered,
            "total_failed": total_failed,
        }
    finally:
        _streaming_active.clear()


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
    plan = build_reorganize_plan(path, cards, job_name=job_name)
    _state["reorg_plan"] = plan
    return plan.to_dict()


def handle_reorganize_execute(params, req_id):
    """Execute a reorganization plan. Streams progress."""
    if proxy_mod is None:
        raise RuntimeError("Transcode module not loaded")

    plan = _state.get("reorg_plan")
    if not plan:
        raise ValueError("No reorganization plan built. Run reorganize_plan first.")

    # Allow overriding job name at execution time
    job_name = params.get("job_name")
    if job_name and job_name != plan.job_name:
        # Rebuild the plan with the new job name
        cards = _state.get("cards_raw", [])
        path = params.get("path", plan.scan_path or str(Path(plan.root_path).parent))
        plan = build_reorganize_plan(path, cards, job_name=job_name)
        _state["reorg_plan"] = plan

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

    try:
        result = execute_reorganize(plan, progress_callback=_make_progress_callback(req_id, "Moved"))
        return result
    finally:
        _streaming_active.clear()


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
        result = undo_reorganize(log_path, progress_callback=_make_progress_callback(req_id, "Restored"))
        return result
    finally:
        _streaming_active.clear()


def handle_detect_reorg_log(params):
    """Search for a _reorganize_log.json in the given path."""
    path = params.get("path")
    if not path:
        raise ValueError("Missing required parameter: path")

    # Search for the log file — it lives inside the job name folder
    from pathlib import Path
    input_dir = Path(path).resolve()
    for item in sorted(input_dir.iterdir()):
        if not item.is_dir() or item.name.startswith('.'):
            continue
        log_file = item / "_reorganize_log.json"
        if log_file.is_file():
            import json as _json
            try:
                with open(log_file, 'r') as f:
                    log_data = _json.load(f)
                return {
                    "found": True,
                    "log_path": str(log_file),
                    "job_name": log_data.get("job_name", ""),
                    "timestamp": log_data.get("timestamp", ""),
                    "move_count": len([
                        m for m in log_data.get("moves", [])
                        if m.get("action") == "move"
                    ]),
                }
            except (OSError, _json.JSONDecodeError):
                pass
    # Also check the input dir itself
    log_file = input_dir / "_reorganize_log.json"
    if log_file.is_file():
        import json as _json
        try:
            with open(log_file, 'r') as f:
                log_data = _json.load(f)
            return {
                "found": True,
                "log_path": str(log_file),
                "job_name": log_data.get("job_name", ""),
                "timestamp": log_data.get("timestamp", ""),
                "move_count": len([
                    m for m in log_data.get("moves", [])
                    if m.get("action") == "move"
                ]),
            }
        except (OSError, _json.JSONDecodeError):
            pass
    return {"found": False}


def handle_cancel(params):
    """Signal render cancellation."""
    _cancel_render.set()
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


# Methods that run synchronously on the main stdin loop
METHODS = {
    "ping": handle_ping,
    "scan": handle_scan,
    "preflight": handle_preflight,
    "detect_job_name": handle_detect_job_name,
    "detect_reorg_log": handle_detect_reorg_log,
    "reorganize_plan": handle_reorganize_plan,
}

# Methods that can be handled while a render is in progress (thread-safe)
INTERRUPT_METHODS = {
    "cancel": handle_cancel,
    "check_resolve": handle_check_resolve,
}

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


def main():
    log.info("Bridge started, waiting for commands...")

    # Queue for requests that arrive during rendering
    render_thread = None

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        try:
            request = json.loads(line)
        except json.JSONDecodeError as e:
            _write_json({"id": None, "error": {"code": -32700, "message": f"Parse error: {e}"}})
            continue

        method = request.get("method", "")

        # If a render is active, only allow interrupt methods.
        # Interrupt methods are handled immediately on the main thread
        # (the render runs in its own thread).
        if _streaming_active.is_set() and method in INTERRUPT_METHODS:
            response = process_request(request)
            _write_json(response)
            continue

        # For streaming methods, run in a thread so we can read interrupt requests.
        # Set _streaming_active BEFORE starting the thread to prevent TOCTOU races.
        if method in STREAMING_METHODS:
            if _streaming_active.is_set():
                # Already rendering — reject the duplicate request
                _write_json({"id": request.get("id"), "error": {
                    "code": -1, "message": "A streaming operation is already in progress"}})
                continue

            _streaming_active.set()

            def run_streaming(req):
                response = process_request(req)
                _write_json(response)

            render_thread = threading.Thread(target=run_streaming, args=(request,), daemon=True)
            render_thread.start()
            continue

        # If render is active and this is NOT an interrupt method, wait for render to finish
        if _streaming_active.is_set():
            log.warning(f"Method '{method}' blocked while streaming operation is active, waiting...")
            if render_thread and render_thread.is_alive():
                render_thread.join()
                render_thread = None

        # Normal synchronous dispatch
        response = process_request(request)
        _write_json(response)

    # Wait for any running render thread
    if render_thread and render_thread.is_alive():
        render_thread.join()

    log.info("Bridge stdin closed, exiting")


if __name__ == "__main__":
    main()
