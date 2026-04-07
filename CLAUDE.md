# Proxy Transcoder — Native macOS App

## What This Is

A native macOS SwiftUI app that automates proxy transcoding for DaVinci Resolve Studio. Scans camera cards (ARRI, Canon, Sony, RED, Blackmagic), creates Resolve timelines, and renders H.264 proxies for Premiere Pro offline editing workflows.

## Architecture

**Swift UI + Python Bridge** — The app is SwiftUI but DaVinci Resolve's scripting API is Python-only, so we use a subprocess bridge:

- **Swift app** → sends JSON-RPC commands over stdin → **Python bridge process** → calls Resolve API → returns JSON over stdout
- The bridge runs `bridge.py` which wraps `resolve_proxy_transcode.py` (the original battle-tested engine, unmodified except filename)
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
        └── resolve_proxy_transcode.py   # Core engine — DO NOT MODIFY (copy from original repo)
```

## Build & Run

```bash
cd ProxyTranscoder
xcodegen generate          # Regenerate .xcodeproj from project.yml
xcodebuild -scheme ProxyTranscoder -configuration Debug build
```

Or open `ProxyTranscoder.xcodeproj` in Xcode and Cmd+R.

Requires: Xcode, macOS 14+, Python 3 (for the bridge subprocess), DaVinci Resolve Studio (must be running for preflight/render).

## Key Technical Decisions

- **`resolve_proxy_transcode.py` is a copy, not a symlink** — bundled in the .app at `Contents/Resources/PythonBridge/`. When the original repo updates, copy the file here and rename to underscores.
- **`project.yml` is the source of truth for the Xcode project** — always edit `project.yml` then run `xcodegen generate`. Never hand-edit the .xcodeproj.
- **App sandbox is OFF** (`com.apple.security.app-sandbox: false`) — required to spawn Python subprocesses and access arbitrary file paths.
- **PythonBridge uses a reader thread** (not async I/O on FileHandle) — continuously reads stdout, dispatches responses by request ID. This allows concurrent requests (e.g., cancel during render).
- **Python bridge runs render in a thread** — main loop stays free to handle interrupt methods (cancel, check_resolve).
- **`_render_active` is set in the main loop before spawning the render thread** — prevents TOCTOU double-render.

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
