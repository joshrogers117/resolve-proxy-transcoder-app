# Proxy Transcoder — Native macOS App

## What This Is

A native macOS SwiftUI app that automates proxy transcoding for DaVinci Resolve Studio. Scans camera cards (ARRI, Canon, Sony, RED, Blackmagic), creates Resolve timelines, and renders H.264 proxies for Premiere Pro offline editing workflows.

## Architecture

**Swift UI + Python Bridge** — The app is SwiftUI but DaVinci Resolve's scripting API is Python-only, so we use a subprocess bridge:

- **Swift app** → sends JSON-RPC commands over stdin → **Python bridge process** → calls Resolve API → returns JSON over stdout
- The bridge runs `bridge.py` which wraps `resolve_proxy_transcode.py` (the core engine) and `detectors.py` (camera detection modules)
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
│       ├── ScanResultsView.swift        # Cards grouped by camera type, detection confidence, proxy status
│       ├── ReorganizeView.swift         # Reorg plan preview, tree, conflicts, undo, progress, completion
│       ├── PreflightView.swift          # Validation results, disk space, camera summary, output routing
│       ├── RenderProgressView.swift     # Progress bar, timeline list, cancel
│       └── ResultsSummaryView.swift     # Per-timeline results, skipped cards, Reveal in Finder
└── Resources/
    └── PythonBridge/
        ├── bridge.py                    # JSON-RPC bridge (threading for render + interrupt methods)
        ├── detectors.py                 # Per-brand camera detector modules (evidence-fusion architecture)
        └── resolve_proxy_transcode.py   # Core engine (scan, preflight, render, reorganize)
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

### Evidence-Fusion Architecture

**Detection is implemented in `detectors.py`** using per-brand detector modules. Each detector collects evidence from multiple sources, and a dispatcher fuses evidence across all detectors to produce a `CameraDetectionResult` with confidence scoring.

**Detector modules:**
- `REDDetector` — `.r3d` extension (definitive), Resolve metadata for model
- `BlackmagicDetector` — `.braw` extension (definitive), MOV header check for Video Assist
- `CanonDetector` — path structure (`/CONTENTS/CLIPS`, `/DCIM/`), XML sidecar, MIF binary, CRM header
- `SonyDetector` — path structure (`/M4ROOT/CLIP/`, `/XDROOT/Clip/`), `MEDIAPRO.XML` sidecar, per-clip Non-Real Time Meta XML sidecar (fallback when M4ROOT stripped)
- `ARRIDetector` — `.ari` extension (definitive), cinema naming + ALE sidecar for `.mxf`/`.mov`
- `PhotoDetector` — photo extensions in known structures (DCIM, raw extensions)
- `AudioRecorderDetector` — folder-based detection for Sound Devices, Zaxcom (Nova, Nomad, Deva), Tentacle, Zoom

**Data flow:**
```
classify_media_file(path, context)
  → Each detector's collect_evidence() runs
  → Evidence grouped by camera_type
  → Best confidence wins; conflicts reported
  → Returns CameraDetectionResult(camera_type, camera_label, confidence, evidence[])
```

**Classification is file-based, not folder-based.** The scan does a recursive walk and classifies each file individually. Never rely on folder naming conventions — DITs use wildly different structures.

**`classify_media_file()` in `detectors.py`** identifies camera type by running all detectors and fusing evidence:
1. **Unique extensions** — `.r3d` → RED, `.braw` → Blackmagic, `.ari` → ARRI, `.crm` → Canon CRM (all definitive)
2. **Path structure markers** — `/CONTENTS/CLIPS` → Canon MXF, `/M4ROOT/CLIP/` → Sony (definitive)
3. **Naming pattern + sidecar evidence** — ARRI requires ALE sidecar or cinema naming pattern; bare `.mov`/`.mxf` files without evidence are NOT assumed to be camera media
4. **Blackmagic MOV detection** — `.mov` files checked for `blackmagic-design` metadata marker in first/last 128KB

**Model refinement is integrated into evidence collection:**
- During scan: each detector collects sidecar evidence (ALE for ARRI, XML/MIF for Canon, MEDIAPRO.XML for Sony, CRM headers for Canon CRM)
- During preflight: `add_resolve_evidence()` adds Resolve's `GetClipProperty()` camera metadata as a second-pass evidence source. Falls back to raw camera string for unknown models not in the MODEL_MAP.

**Confidence levels:** `definitive` > `strong` > `inferred` > `unresolved`. Conflicts (multiple camera types at same confidence) produce `conflicting` with candidates list.

**Detector caches** are stored in a shared `context` dict passed through the scan, not module-level globals. This includes ALE file cache, ALE directory cache, MIF cache, and Blackmagic MOV cache.

**Model maps must be ordered longest-first** to prevent substring shadowing (e.g., "ALEXA Mini LF" before "ALEXA Mini", "V-RAPTOR XL" before "V-RAPTOR"). Model maps live inside each detector class as `MODEL_MAP`.

### Card Identity

Cards are grouped by `(camera_label, card_id, card_folder)` — the `card_folder` component prevents merging separate offloads that share a reel ID. Collision detection flags when multiple cards share `(camera_type, card_id)` from different folders, adding `offload_index` and `collision_warning` to the card.

### Proxy Status Detection

Proxy detection is **card-scoped** — each card is checked against its specific `_Proxy` folder (derived from `_find_camera_type_folder()`), not a global stem match. Status is one of:
- `"complete"` — all clips have proxies → skipped at preflight
- `"partial"` — some clips have proxies → existing proxies cleaned, full re-render
- `"none"` — no proxies found

`cleanup_partial_proxies()` deletes only proxy files whose stems match clips in the card, scoped to that card's proxy folder.

## Footage Reorganization Design

**Reorganizes DIT-offloaded drives into a standard folder structure** before proxy transcoding. Target structure:
```
{job_name}/{YYYYMMDD}/Videos/{CameraModel}/{CardFolder}
{job_name}/{YYYYMMDD}/Audio/{RecorderModel}/{CardFolder}
{job_name}/{YYYYMMDD}/Photos/{CameraModel}/{PhotoFolder}
```

**Plan → Execute → Undo workflow:**
1. `build_reorganize_plan()` computes all source → destination mappings without moving anything
2. `execute_reorganize()` moves folders via `os.rename` (atomic, same-filesystem only), writes `_reorganize_log.json`
3. `undo_reorganize()` reads the log and reverses all moves, recreating any cleaned-up directories

**Conflict detection** — duplicate destinations are detected and reported as `ReorgConflict` objects with `conflict_type` (duplicate_card, duplicate_report, cross_type). Currently auto-suffixed for safety, but conflicts are surfaced in the Swift UI for user review. The preview tree groups reel nodes by destination folder name (not `move.reel`), so auto-suffixed duplicate offloads appear as separate entries.

**Photo folder detection** — `_find_photo_folders()` finds folders containing photo files (`.cr2`, `.arw`, `.heic`, `.jpg`, etc.) in known structures (DCIM) or standalone. Photos are reorganized under `Photos/` but never proxied.

**Report folder detection** — only moves card-level `_Reports` siblings (e.g., `CanonA_0003_Reports`), not DIT wrapper-level reports (e.g., `B001_jobname_date_Reports`). The wrapper reports belong to the offload job, not the camera card.

**MP3 companion card detection** — audio recorders like the Sound Devices 833 write MP3 copies to a second SD card. These folders contain only `.mp3` files and lack recorder clues in their path. They're matched to a known recorder on the same date and labeled as `{recorder} MP3` (e.g., `833 MP3`).

**Job name inference** — strips common DIT suffixes like "Backup", "Master", "Copy" from volume names. When the input is a subfolder of a volume (e.g., `/Volumes/BACKUP/ado_5982_paypal-webinar`), checks the folder's own name first. Falls back to searching children.

**Anti-nesting** — when the detected job name matches the input folder name, `root_path = input_dir` (no nested job folder). `scan_path` is stored in the plan to decouple cleanup walk from `root_path`. This handles template-structured drives where the scan target IS the job folder.

**Date extraction** — walks up ancestor folders looking for `YYYY_MM_DD` or `YYYYMMDD` patterns. Falls back to YYMMDD embedded in clip filenames (e.g., `A001C001_260203N5_CANON.CRM` → `20260203`), using the earliest date across all clips in a card to handle timezone drift. Last resort: file modification time.

**Card name mismatch detection** — when a DIT folder name follows the `{Letter}_{Model}` pattern (e.g., `A_C400`) and the embedded model doesn't match the CRM/XML-detected camera, the folder is renamed to the card_id (e.g., `A001`). Correctly labeled folders are kept as-is.

## Output Routing

Two modes for proxy output, selectable at preflight:
- **Sibling** (default): `{CameraFolder}/../{CameraFolder}_Proxy/` — proxies next to source
- **Custom Root**: `{CustomPath}/{CameraFolder}_Proxy/` — for LucidLink or other destinations

The `output_mode` parameter flows from Swift → bridge.py → `render_proxies()`.

**Custom output validation** — when the user selects a custom folder, `validateCustomOutput()` checks directory existence, writability (via test file create/delete), and available disk space against the preflight estimate. The render button is gated by `canStartRender` which incorporates validation state.

## Key Technical Decisions

- **`detectors.py` is the detection layer** — all camera model maps, sidecar parsing, and evidence collection live here. `resolve_proxy_transcode.py` imports `classify_media_file` from detectors. Do NOT add detection logic to the engine file.
- **`resolve_proxy_transcode.py` has DIVERGED from the original repo** — the scan logic was completely refactored (bottom-up recursive instead of top-down folder guessing). Both repos have the same refactored code but they are maintained separately.
- **`project.yml` is the source of truth for the Xcode project** — always edit `project.yml` then run `xcodegen generate`. Never hand-edit the .xcodeproj.
- **App sandbox is OFF** (`com.apple.security.app-sandbox: false`) — required to spawn Python subprocesses and access arbitrary file paths.
- **PythonBridge uses a reader thread** (not async I/O on FileHandle) — continuously reads stdout, dispatches responses by request ID. This allows concurrent requests (e.g., cancel during render).
- **Python bridge runs render in a thread** — main loop stays free to handle interrupt methods (cancel, check_resolve).
- **`_streaming_active` is set in the main loop before spawning any streaming thread** (render, reorganize, undo) — prevents TOCTOU double-execution.
- **Card-level labels are refreshed after preflight** — when Resolve metadata refines clip camera types, the card's `camera_type` and `camera_label` are updated to match. Only overwrites if the card still has a generic classification (e.g., "Canon_MXF", not already "C400").
- **Render FPS uses Resolve's own ETA** — `frames_remaining / (EstimatedTimeRemainingInMs / 1000)`. Resolve 20 does NOT return `TimeTakenToRenderInMs`; only `EstimatedTimeRemainingInMs` and `CompletionPercentage`. Calculating from elapsed time underreports due to startup overhead.
- **Never `print()` to stdout in the Python engine** — all output to stdout is JSON protocol. Use `log.info()` (goes to stderr) for diagnostics. The `bridge.py` debug log file (`~/Desktop/proxy-transcoder-debug.log`) is non-fatal — if the Desktop is unwritable, file logging is silently skipped.
- **Timeline frame counts from Resolve API** — `timeline.GetEndFrame() - timeline.GetStartFrame()` after timeline creation. These include timecode offset but the difference is correct content frame count.
- **`read_clip_properties()` matches by full path** — imported Resolve items are matched back to `MediaClip` objects by `GetClipProperty("File Path")`, not filename. Falls back to filename matching only for single unambiguous candidates. This prevents duplicate basenames across offloads from overwriting each other's metadata.
- **Post-render verification is job-scoped** — `_post_render_cleanup()` tracks `_expected_stems` per render job and only counts output files matching those stems, not the entire shared output folder. `_post_render_cleanup` is called once in `render_proxies()` — bridge.py does NOT call it again.

## Known Design Issues

- **`clip.camera_type` holds a model label** (e.g., "C300Mk3") while **`card.camera_type` holds an ecosystem type** (e.g., "Canon_MXF") until preflight, then also becomes a model label. Same field name, different semantics. Be careful when using `camera_type` — check whether you need the ecosystem type or the display label.
- **`CAMERA_STRUCTURES` dict is vestigial** — only used as a guard in the Resolve metadata fallback path. The real detection logic is in `detectors.py`.

## Related Projects

- **resolve-proxy-transcoder** (`/Users/josh/Developer/resolve-proxy-transcoder`) — Original Python-only version. Scan logic synced with this app.
- **dit-report** (`/Users/josh/Developer/dit-report`) — DIT Report Manager web app. Camera brand keyword lists (RED, ARRI, Blackmagic, Sony, Canon, DJI, Nikon, Apple sub-models) were referenced when building model maps here.

## Workflow States

`folderSelection → scanning → scanResults → [reorganizing → reorganizeComplete →] preflighting → preflightResults → rendering → renderComplete`

Reorganization is optional — triggered from scan results via a sheet. The reorg step moves camera card folders into a standard structure (`{job}/{date}/Videos/{model}/`, `{job}/{date}/Audio/{recorder}/`, `{job}/{date}/Photos/{camera}/`). Undo is available from the completion screen using `_reorganize_log.json`.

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
