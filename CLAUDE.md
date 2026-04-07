# Proxy Transcoder — Native macOS App

## What This Is

A native macOS SwiftUI app that automates proxy transcoding for DaVinci Resolve Studio. Scans camera cards (ARRI, Canon, Sony, RED, Blackmagic), creates Resolve timelines, and renders H.264 proxies for Premiere Pro offline editing workflows.

## Architecture

**Swift UI + Python Bridge** — The app is SwiftUI but DaVinci Resolve's scripting API is Python-only, so we use a subprocess bridge:

- **Swift app** → sends JSON-RPC commands over stdin → **Python bridge process** → calls Resolve API → returns JSON over stdout
- The bridge runs `bridge.py` which wraps `resolve_proxy_transcode.py` (the original engine, with scan logic refactored for the app)
- Progress updates during render stream as JSON lines with `"progress"` key; final result has `"result"` key
- Requests are correlated by `"id"` field for concurrent request support
- `cancel` and `check_resolve` are interrupt methods that work even during an active render

## Project Structure

```
ProxyTranscoder/
├── project.yml                          # xcodegen spec — run `xcodegen generate` after changes
├── ProxyTranscoder.xcodeproj/           # Generated — do NOT edit directly
├── ProxyTranscoder/
│   ├── ProxyTranscoderApp.swift         # @main entry
│   ├── ContentView.swift                # Workflow router + Resolve status badge
│   ├── Models/
│   │   └── AppState.swift               # @MainActor @Observable — all app state + workflow actions
│   ├── Services/
│   │   └── PythonBridge.swift           # Subprocess manager, reader thread, request correlation
│   └── Views/
│       ├── FolderPickerView.swift       # NSOpenPanel + drag-and-drop
│       ├── ScanResultsView.swift        # Cards grouped by camera type
│       ├── PreflightView.swift          # Validation results, disk space, camera summary
│       ├── RenderProgressView.swift     # Progress bar, timeline list, cancel
│       └── ResultsSummaryView.swift     # Per-timeline results, Reveal in Finder
└── Resources/
    └── PythonBridge/
        ├── bridge.py                    # JSON-RPC bridge (threading for render + interrupt methods)
        └── resolve_proxy_transcode.py   # Core engine (diverged from original — has refactored scan)
```

## Build & Run

```bash
cd ProxyTranscoder
xcodegen generate          # Regenerate .xcodeproj from project.yml
xcodebuild -scheme ProxyTranscoder -configuration Debug build
```

Or open `ProxyTranscoder.xcodeproj` in Xcode and Cmd+R.

Requires: Xcode, macOS 14+, Python 3 (for the bridge subprocess), DaVinci Resolve Studio (must be running for preflight/render).

## Camera Detection Design

**Classification is file-based, not folder-based.** The scan does a recursive walk and classifies each file individually. Never rely on folder naming conventions — DITs use wildly different structures.

`classify_media_file()` identifies camera type by:
1. **Unique extensions** — `.r3d` → RED, `.braw` → Blackmagic, `.ari` → ARRI, `.crm` → Canon CRM
2. **Path structure markers** — `/CONTENTS/CLIPS` → Canon MXF, `/M4ROOT/CLIP/` → Sony
3. **Naming pattern + sidecar evidence** — ARRI requires ALE sidecar or cinema naming pattern; bare `.mov`/`.mxf` files without evidence are NOT assumed to be camera media
4. **Blackmagic MOV detection** — `.mov` files without cinema naming are checked for `blackmagic-design` metadata marker in first/last 128KB (catches Video Assist recordings)

**Model refinement** happens in two stages:
- During scan: sidecar-based detection (ALE for ARRI, XML for Canon MXF, CRM headers for Canon CRM, MEDIAPRO.XML for Sony)
- During preflight: Resolve's `GetClipProperty()` provides camera model metadata — used to identify RED sub-models (V-Raptor, Komodo, etc.) and Blackmagic models (URSA, BMPCC variants) which have no sidecar-based detection

**Model maps must be ordered longest-first** to prevent substring shadowing (e.g., "ALEXA Mini LF" before "ALEXA Mini", "V-RAPTOR XL" before "V-RAPTOR").

## Key Technical Decisions

- **`resolve_proxy_transcode.py` has DIVERGED from the original repo** — the scan logic was completely refactored (bottom-up recursive instead of top-down folder guessing). Both repos have the same refactored code but they are maintained separately.
- **`project.yml` is the source of truth for the Xcode project** — always edit `project.yml` then run `xcodegen generate`. Never hand-edit the .xcodeproj.
- **App sandbox is OFF** (`com.apple.security.app-sandbox: false`) — required to spawn Python subprocesses and access arbitrary file paths.
- **PythonBridge uses a reader thread** (not async I/O on FileHandle) — continuously reads stdout, dispatches responses by request ID. This allows concurrent requests (e.g., cancel during render).
- **Python bridge runs render in a thread** — main loop stays free to handle interrupt methods (cancel, check_resolve).
- **`_render_active` is set in the main loop before spawning the render thread** — prevents TOCTOU double-render.
- **ALE directory checks are cached** (`_ale_dir_cache`) — prevents redundant `iterdir()` calls for every clip in the same folder.
- **Card-level labels are refreshed after preflight** — when Resolve metadata refines clip camera types, the card's `camera_type` and `camera_label` are updated to match.
- **Render FPS uses Resolve's own ETA** — `frames_remaining / (EstimatedTimeRemainingInMs / 1000)`. Resolve 20 does NOT return `TimeTakenToRenderInMs`; only `EstimatedTimeRemainingInMs` and `CompletionPercentage`. Calculating from elapsed time underreports due to startup overhead.
- **Never `print()` to stdout in the Python engine** — all output to stdout is JSON protocol. Use `log.info()` (goes to stderr) for diagnostics. The `bridge.py` debug log file (`~/Desktop/proxy-transcoder-debug.log`) can be enabled for troubleshooting.
- **Timeline frame counts from Resolve API** — `timeline.GetEndFrame() - timeline.GetStartFrame()` after timeline creation. These include timecode offset but the difference is correct content frame count.

## Related Projects

- **resolve-proxy-transcoder** (`/Users/josh/Developer/resolve-proxy-transcoder`) — Original Python-only version. Scan logic synced with this app.
- **dit-report** (`/Users/josh/Developer/dit-report`) — DIT Report Manager web app. Camera brand keyword lists (RED, ARRI, Blackmagic, Sony, Canon, DJI, Nikon, Apple sub-models) were referenced when building model maps here.

## Workflow States

`folderSelection → scanning → scanResults → preflighting → preflightResults → rendering → renderComplete`

Any state can transition to `error` (with back-to-start). The Resolve connection monitor runs every 5s, pauses during rendering.

## Testing the Bridge Standalone

```bash
echo '{"id":1,"method":"ping","params":{}}' | python3 ProxyTranscoder/Resources/PythonBridge/bridge.py
# → {"id": 1, "result": "pong"}

echo '{"id":1,"method":"scan","params":{"path":"/path/to/cards"}}' | python3 ProxyTranscoder/Resources/PythonBridge/bridge.py
```

## Distribution (Phase 3 — not yet implemented)

- Signed + notarized DMG with drag-to-install
- Sparkle 2 for auto-updates
- GitHub Releases for hosting
- Apple Developer ID: available (josh has an Apple Developer account)
