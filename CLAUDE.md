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
tests/                                    # stdlib unittest harness (synthetic fixtures, no real media)
docs/audit/                               # AUDIT-FINDINGS.md, IMPLEMENTATION-PLAN.md (hardening audit + plan)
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

## Fail-Safe Design Principle (governing principle)

**When detection is not certain, the engine STOPS and surfaces the card for user review instead of guessing and moving media.** Refusing to move is recoverable; moving wrong footage is not. This principle governs detection, reorganization, and proxy scoping below — every ambiguity resolves toward "do nothing and ask" rather than "guess and act". Concretely it shows up as: the needs-review confidence gate, blocked (not auto-suffixed) destination collisions, subtree-purity gates on audio/photo walk-ups, validated dates, and label sanitization.

## Camera Detection Design

### Evidence-Fusion Architecture

**Detection is implemented in `detectors.py`** using per-brand detector modules. Each detector collects evidence from multiple sources, and a dispatcher fuses evidence across all detectors to produce a `CameraDetectionResult` with confidence scoring.

**Detector modules:**
- `REDDetector` — `.r3d` extension (definitive), Resolve metadata for model
- `BlackmagicDetector` — `.braw` extension (definitive), MOV header check for Video Assist
- `CanonDetector` — path structure (`/CONTENTS/CLIPS`, `/DCIM/`, `/XFVC/` XF-AVC reels on R5 Mk II/R1 hybrids — CPF sidecar + `_CANON` name when flattened), XML sidecar, MIF binary, CRM header. Current cinema bodies (C400, C80, C50) write ONE card root holding every format: XF-AVC `.MXF` in `CONTENTS/CLIPS001`, Cinema RAW Light `.CRM` in `CRM/REEL_xxxx`, XF-AVC S / XF-HEVC S `.MP4` in `XFVC/REEL_xxxx` (all three become one card). Verified against real C400 (CRM, MXF) and C50 (XFVC MP4) cards; no real C50 CRM sample yet. MXF model order is XML `<ModelName>` → `INDEX.MIF` → MXF header, each tried independently, and the evidence names the source that hit. Real C400/C50 XML sidecars are NewsML with NO model, so `INDEX.MIF` is what names the body. The CRM model sits in the CMT1 box (byte ~412 on a C400), read from the first 64 KB.
- `SonyDetector` — path structure (`/M4ROOT/CLIP/`, `/XDROOT/Clip/`), `MEDIAPRO.XML` sidecar, per-clip Non-Real Time Meta XML sidecar (fallback when M4ROOT stripped)
- `ARRIDetector` — `.ari` extension (definitive), cinema naming + ALE sidecar for `.mxf`/`.mov`
- `AppleDetector` — "cardless" iPhone/iPad footage: `.mov`/`.mp4` whose QuickTime `moov/meta` keys name an Apple device (strong): Camera app writes `make=Apple` + `model=iPhone 15 Pro`; the Blackmagic Camera iOS app writes NO make key, `model=Apple iPhone 18 Pro Max 24mm`, `com.apple.proapps.manufacturer=Apple Inc.` and `com.blackmagic-design.*` keys — so the family is matched as a word anywhere in the model and `BlackmagicDetector` stands down on any Apple-device file (`_is_apple_device_file`), never claiming a phone clip as a Blackmagic camera. Walks the atom tree with a few header seeks (no multi-MB tail read). Ecosystem `camera_type` is `Apple`; label is the device FAMILY (`iPhone`/`iPad`, which are real routing labels — a bare `Apple` label is generic → review). Card = the clip's parent folder; card_id falls back to the folder name.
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
5. **Apple QuickTime keys** — `.mov`/`.mp4` with `com.apple.quicktime.make/model` keys → `Apple` ecosystem, `iPhone`/`iPad` label. A plain `.mov` with no keys (re-encoded phone clip) stays unclaimed.

**Model refinement is integrated into evidence collection:**
- During scan: each detector collects sidecar evidence (ALE for ARRI, XML/MIF for Canon, MEDIAPRO.XML for Sony, CRM headers for Canon CRM)
- During preflight: `add_resolve_evidence()` adds Resolve's `GetClipProperty()` camera metadata as a second-pass evidence source. Falls back to raw camera string for unknown models not in the MODEL_MAP.

**Confidence levels:** `definitive` > `strong` > `inferred` > `unresolved`. Conflicts (multiple camera types at same confidence) produce `conflicting` with candidates list.

### In-Camera Proxies (never transcoded)

Bodies that record a proxy alongside the original stamp it with the same make/model, so every detector would claim it as a second set of originals. `in_camera_proxy_reason(path)` in `detectors.py` (pure path check) recognizes them:
- **Canon** C400/C80/C50: `<clip>_CANON_Proxy.MP4` (+ .XML/.CPF) — verified on real cards; the original's NewsML XML lists it as `rendition="rnd:lowRes"`. DITs offload the proxy SD card into a flattened sibling such as `CanonF_0001_InCamProxy`.
- **Sony** XAVC `M4ROOT/SUB/C0001S03.MP4`, XDCAM `XDROOT/Sub/` (no `/M4ROOT/CLIP/` marker, but MEDIAPRO.XML would otherwise claim them).
- A file directly in a folder whose name ENDS in a proxy word (`Proxy`, `Proxies`, `…InCamProxy`, `A001 Proxy`) — Blackmagic's `Proxy/` layout and DIT offload folders.

`scan_input_folder` skips them before classification and records the skip (`get_scan_in_camera_proxies()` → bridge `scan` result `in_camera_proxies` → "N in-camera proxies skipped" in the scan sidebar), so leaving them out is never silent. `in_camera_proxy_source_stem()` maps a proxy back to its original's stem (used by the reorg companion check).

### Needs-Review Confidence Gate

The engine no longer blindly trusts `detection.camera_label`. `_evaluate_card_review(card)` (called during scan after grouping) flags a card `needs_review` — **and the planner EXCLUDES needs-review cards from auto-moves** — when ANY of:
- detection confidence is `conflicting`, or below `strong`/`definitive`;
- the label is a bare generic ecosystem token (`GENERIC_ECOSYSTEM_LABELS` set: `RED`, `Blackmagic`, `Canon`, `Canon_MXF`/`MP4`/`CRM`, `Sony`, `ARRI`, `Photo`, `Unknown`, `Unknown_Recorder`) — we can't safely name a model folder;
- the label is single-letter / junk (e.g. a Resolve "Camera A" unit letter — never a real model);
- its clips disagree on refined model (distinct per-clip `camera_type`).

Each flagged card carries `review_reason`, `suggested_label`, and `candidates` for the UI. Resolution is via user **camera assignments**: `apply_card_assignments(cards, assignments)` keys choices by **card source path** (not `card_id`, which collides across offloads), runs `sanitize_label` on the user's label, clears `needs_review` for assigned cards, and collision re-checks run again after assignment so an assignment that creates a new collision still ends up blocked. Assignments flow Swift → bridge → `build_reorganize_plan` / `execute_reorganize` / render. A card blocked for a NON-identity safety reason (unclassified-media / contains-video) requires explicit `confirm=true`, not just a label.

### Label Sanitization

`sanitize_label(label, fallback)` — any camera/recorder label that becomes a destination path component passes through here first (header/metadata/Resolve-derived labels are untrusted). It strips path separators and `..` traversal, removes ASCII control chars, collapses whitespace to `_`, charset-restricts to `[A-Za-z0-9 _.+-]`, trims, caps to 40 chars, and falls back to the ecosystem token if the result is empty. Labels can never become path traversal or overlong folder names.

**Detector caches** are stored in a shared `context` dict passed through the scan, not module-level globals. This includes ALE file cache, ALE directory cache, MIF cache, and Blackmagic MOV cache.

**Model maps must be ordered longest-first** to prevent substring shadowing (e.g., "ALEXA Mini LF" before "ALEXA Mini", "V-RAPTOR XL" before "V-RAPTOR"). Model maps live inside each detector class as `MODEL_MAP`. Longest-first only protects against keys that ARE in the map, so Canon matching and the shared Resolve matcher also go through `_model_key_in`: a key ending in a digit can't match when another digit follows (`EOS C50` ≠ `EOS C500`, `EOS C70` ≠ `EOS C700`, `EOS R5` ≠ `EOS R50`). A trailing letter still matches (`ILME-FX6V`).

### Card Identity

Cards are grouped by `(camera_label, card_id, card_folder)` — the `card_folder` component prevents merging separate offloads that share a reel ID. Collision detection flags when multiple cards share `(camera_type, card_id)` from different folders, adding `offload_index` and `collision_warning` to the card.

### Proxy Status Detection (per-card scoping)

Proxy folders are derived through **one shared helper** — `derive_proxy_dir` / `_assign_proxy_dirs` / `_proxy_base_dir` / `_resolve_proxy_subfolders` — used identically by detection, cleanup, AND render, for **both** sibling and custom-root output modes. Disambiguation is **collision-aware**: cards sharing a camera-type `_Proxy` folder get per-card subfolders ONLY when their proxy filename stems actually overlap (casefolded union of `_acceptable_proxy_stems`); cards with disjoint filenames (e.g. ARRI reels, which embed the reel in every clip name) share the flat per-camera folder that editors expect. Because detection, cleanup, and render all agree on the directory and are stem-scoped, `cleanup_partial_proxies()` can never delete another card's proxies.

`output_mode` / `output_base` now thread all the way into preflight (not just render), so existing-proxy detection runs against the ACTUAL chosen destination. Status is one of:
- `"complete"` — every clip has a usable proxy → skipped at preflight. A proxy counts as usable only if a stem-matching file is `>= 8KB` (`_MIN_PROXY_BYTES`) AND its mtime is `>= source` mtime minus a camera-clock skew tolerance (`_PROXY_MTIME_SKEW_TOLERANCE_SEC`, 26h — camera clocks run hours off the machine clock; source mtimes in the future are ignored as provably unreliable). A zero-byte / truncated / genuinely stale same-name file does NOT mark a card complete.
- `"partial"` — some clips have proxies → existing proxies cleaned, full re-render
- `"none"` — no proxies found

`cleanup_partial_proxies()` deletes only proxy files whose stems match clips in the card, scoped to that card's own derived `_Proxy` folder.

**`UseUniqueFilenames` is `False`** — collision-aware per-card subfolders already prevent cross-card filename collisions, and keeping source stems intact keeps post-render stem verification accurate.

## Footage Reorganization Design

**Reorganizes DIT-offloaded drives into a standard folder structure** before proxy transcoding. Target structure:
```
{job_name}/{YYYYMMDD}/Videos/{CameraModel}/{CardFolder}
{job_name}/{YYYYMMDD}/Audio/{RecorderModel}/{CardFolder}
{job_name}/{YYYYMMDD}/Photos/{CameraModel}/{PhotoFolder}
```

**Plan → Execute → Undo workflow:**
1. `build_reorganize_plan()` computes all source → destination mappings without moving anything
2. `execute_reorganize()` moves folders via `os.rename` (atomic, same-filesystem only), writing a crash-safe transactional `_reorganize_log.json` (see below)
3. `undo_reorganize()` reads the log and reverses moves, recreating only the directories the reorg created

**Crash-safe transactional log** — `_reorganize_log.json` is **VERSION 2** (`REORG_LOG_VERSION = 2`). The FULL planned move list is written (`status="in_progress"`, every move `pending`) and fsync'd BEFORE the first `os.rename`. Each move flips `moving` → `done`/`failed`, and a `created_dirs` list tracks directories the reorg made. Every log write is atomic: temp file in the same dir → `flush()` + `os.fsync()` → `os.replace()` → directory fsync, so on-disk state is always a complete previous-or-next version, never a torn write. `undo_reorganize` runs from a partial/`in_progress` (or `failed`/`complete`/`cancelled`) log, reverses only `done` moves in reverse order, REFUSES to clobber an occupied source, and recreates only `created_dirs`. It also reads VERSION 1 logs (falls back to `cleaned_dirs`).

**Collision handling — BLOCK, don't auto-suffix.** Duplicate destinations are detected with **case-insensitive keys** (`os.path.normcase` + `casefold` so case-only variants collide on APFS/HFS+) and reported as `ReorgConflict` (`conflict_type`: `duplicate_card`, `duplicate_report`, `cross_type`). `duplicate_card` / `cross_type` / offload-identity collisions are **BLOCKED** (added to `plan.blocked`, excluded from executable `plan.moves`) for user disambiguation — they are NO LONGER silently auto-suffixed. Only the harmless `duplicate_report` case auto-suffixes. **Self-nested moves** (destination inside the source) are blocked (`_is_self_nested_move`). An **unclassified-media safety net** blocks folders containing unknown media from being engulfed by the audio/photo walk-ups (surfaced as `plan.blocked` with reason `unclassified-media` / `contains-video`).

**Photo folder detection** — `_find_photo_folders()` finds folders containing photo files (`.cr2`, `.arw`, `.heic`, `.jpg`, etc.) in known structures (DCIM) or standalone. Photos are reorganized under `Photos/` but never proxied. The photo `card_root` is scoped to the DCIM/photo subtree (not an over-broad parent), and a `.dng` only counts as a photo when it sits under a `/DCIM/` ancestor (otherwise it's treated as foreign media, not a photo).

**Report folder detection** — only moves card-level `_Reports` siblings (e.g., `CanonA_0003_Reports`), not DIT wrapper-level reports (e.g., `B001_jobname_date_Reports`). The wrapper reports belong to the offload job, not the camera card.

**In-camera proxy folders travel with their card** — `_in_camera_proxy_companions()` adds a move for any SIBLING folder of the card that holds ONLY in-camera proxies of THIS card's clips (+ sidecars), e.g. `CanonF_0001_InCamProxy` → `{date}/Videos/C400/CanonF_0001_InCamProxy`. A DIT suffix is kept on the cleaned card name; a generic name (`Proxy`) becomes `{card}_InCamProxy` — never `{card}_Proxy`, which is the app's render-output convention. A proxy folder that matches no card (or holds anything else) is left in place. In-camera proxies are never "unclassified media", but purity checks still count them as VIDEO so audio/photo walk-ups can't engulf them. Companion moves (`_Reports` and proxy folders) are blocked together with their card when the card's move hits the duplicate-destination net.

**Audio/photo subtree-purity safety** — the recorder model is derived ONLY from the card's own name + immediate-child names (+ on-card marker files like MHL/CSV sound reports), NEVER from ancestors / job / volume. Audio and photo walk-ups never adopt a subtree that contains video or unclassified media — `_check_subtree_purity()` descends into `*_Proxy` and hidden dirs so an impure subtree can't sneak past. Impure ancestors/roots are surfaced as `plan.blocked` rather than engulfed.

**MP3 companion card detection** — audio recorders like the Sound Devices 833 write MP3 copies to a second SD card. These folders contain only `.mp3` files and lack recorder clues in their path. They're matched to a known recorder by **clip stem / reel overlap** (the WAV and its MP3 mirror share the same scene/take stem) — NOT by date — and labeled `{recorder} MP3` (e.g., `833 MP3`). Ambiguous/no-overlap companions stay `Unknown_Recorder`.

**Job name inference** — strips common DIT suffixes like "Backup", "Master", "Copy" from volume names. When the input is a subfolder of a volume (e.g., `/Volumes/BACKUP/ado_5982_paypal-webinar`), checks the folder's own name first. Falls back to searching children.

**Anti-nesting** — when the detected job name matches the input folder name, `root_path = input_dir` (no nested job folder). `scan_path` is stored in the plan to decouple cleanup walk from `root_path`. This handles template-structured drives where the scan target IS the job folder.

**Date extraction (validated)** — all date tokens are validated by `_parse_valid_date(y, m, d)`: a real calendar date with year in `[2000, now+1]`. Tokens are matched only at non-digit boundaries so serial numbers, resolutions (`3840`), and phone numbers can't be mistaken for dates; 2-digit years map to `20YY` then validate. Per-card priority: (1) earliest VALID clip-filename date after outlier removal — `_select_date_after_outlier_removal` drops candidates more than 3 days from the median, discarding a single battery-reset / mis-clocked clip; (2) else the nearest VALID ancestor folder-name date; (3) last resort, earliest mtime across ALL clips. A card's `_Reports` move reuses its video move's date.

**Card name mismatch detection** — when a DIT folder name follows the `{Letter}_{Model}` pattern (e.g., `A_C400`) and the embedded model doesn't match the CRM/XML-detected camera, the folder is renamed to the card_id (e.g., `A001`). Correctly labeled folders are kept as-is.

## Output Routing

Two modes for proxy output, selectable at preflight:
- **Sibling** (default): `{CameraFolder}/../{CameraFolder}_Proxy/` — proxies next to source
- **Custom Root**: `{CustomPath}/{CameraFolder}_Proxy/` — for LucidLink or other destinations
- **Cardless iPhone/iPad folders** (ecosystem `Apple`): the folder name is NOT a camera name, so the `_Proxy` leaf is `{label}_Proxy` (`iPhone_Proxy`) placed **next to the source folder** (`{SourceFolder}/../iPhone_Proxy/`, or `{CustomPath}/iPhone_Proxy/`). Implemented as the `base_name` override of `_proxy_base_dir` via `_proxy_base_name_for`; `_find_camera_type_folder` anchors on the source folder itself (never walks up to `Videos/`). Collision-aware subfolders still apply when two phone folders share filenames.

The `output_mode` / `output_base` parameters flow from Swift → bridge.py → preflight AND `render_proxies()`. Both modes resolve their `_Proxy` directory through the single shared `_proxy_base_dir` / `derive_proxy_dir` helper (see Proxy Status Detection), so detection, cleanup, and render always agree on the destination.

**Custom output validation** — when the user selects a custom folder, `validateCustomOutput()` checks directory existence, writability (via test file create/delete), and available disk space against the preflight estimate. The render button is gated by `canStartRender` which incorporates validation state.

## Key Technical Decisions

- **`detectors.py` is the detection layer** — all camera model maps, sidecar parsing, and evidence collection live here. `resolve_proxy_transcode.py` imports `classify_media_file` from detectors. Do NOT add detection logic to the engine file.
- **`resolve_proxy_transcode.py` has DIVERGED from the original repo** — the scan logic was completely refactored (bottom-up recursive instead of top-down folder guessing). Both repos have the same refactored code but they are maintained separately.
- **`project.yml` is the source of truth for the Xcode project** — always edit `project.yml` then run `xcodegen generate`. Never hand-edit the .xcodeproj.
- **App sandbox is OFF** (`com.apple.security.app-sandbox: false`) — required to spawn Python subprocesses and access arbitrary file paths.
- **PythonBridge uses a reader thread** (not async I/O on FileHandle) — continuously reads stdout, dispatches responses by request ID. This allows concurrent requests (e.g., cancel during render).
- **Python bridge runs render in a thread** — main loop stays free to handle interrupt methods (cancel, check_resolve).
- **`_streaming_active` is set in the main loop before spawning any streaming thread** (render, reorganize, undo) — prevents TOCTOU double-execution.
- **Reorg runs on a NON-daemon thread with graceful teardown** — `bridge.py` keeps a `_reorg_thread` reference and installs a SIGTERM handler + `atexit` backstop (`_graceful_teardown`) that sets `_cancel_reorg`, lets the in-flight move finish, flushes the durable log, and joins the thread before exit. `cancel` works mid-reorg: `execute_reorganize` checks `_cancel_reorg` BETWEEN moves (never mid-rename) and flushes the log before honoring it. The transactional log makes an abrupt kill recoverable; this makes a graceful app-quit actually graceful.
- **Scan surfaces unreadable subtrees** — `os.walk(onerror=...)` records permission/I/O failures into `get_scan_warnings()` (instead of silently dropping that subtree's media) and the warnings are surfaced at preflight, so an incomplete scan is never reported as a clean success.
- **Card-level labels are refreshed after preflight** — when Resolve metadata refines clip camera types, the card's `camera_type` and `camera_label` are updated to match. Only overwrites if the card still has a generic classification (e.g., "Canon_MXF", not already "C400").
- **Render FPS uses Resolve's own ETA** — `frames_remaining / (EstimatedTimeRemainingInMs / 1000)`. Resolve 20 does NOT return `TimeTakenToRenderInMs`; only `EstimatedTimeRemainingInMs` and `CompletionPercentage`. Calculating from elapsed time underreports due to startup overhead.
- **Never `print()` to stdout in the Python engine** — all output to stdout is JSON protocol. Use `log.info()` (goes to stderr) for diagnostics. The `bridge.py` debug log file (`~/Desktop/proxy-transcoder-debug.log`) is non-fatal — if the Desktop is unwritable, file logging is silently skipped.
- **Timeline frame counts from Resolve API** — `timeline.GetEndFrame() - timeline.GetStartFrame()` after timeline creation. These include timecode offset but the difference is correct content frame count.
- **`read_clip_properties()` matches by full path** — imported Resolve items are matched back to `MediaClip` objects by `GetClipProperty("File Path")`, not filename. Falls back to filename matching only for single unambiguous candidates. This prevents duplicate basenames across offloads from overwriting each other's metadata.
- **Post-render verification is job-scoped** — `_post_render_cleanup()` tracks `_expected_stems` per render job and only counts output files matching those stems, not the entire shared output folder. `_post_render_cleanup` is called once in `render_proxies()` — bridge.py does NOT call it again.

## Known Design Issues

- **`clip.camera_type` holds a model label** (e.g., "C300Mk3") while **`card.camera_type` holds an ecosystem type** (e.g., "Canon_MXF") until preflight (or until a user assignment), then also becomes a model label. Same field name, different semantics. Be careful when using `camera_type` — check whether you need the ecosystem type or the display label. The `GENERIC_ECOSYSTEM_LABELS` set is what the review gate uses to tell "still a bare ecosystem type" from "a real model".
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

## Testing (synthetic-fixture harness)

A synthetic-fixture test harness lives in `tests/` (stdlib `unittest`). Tests build temp dirs with tiny stub media via `fixtures.py` — they **never touch real footage**. Run:

```bash
python3 -m unittest discover -s tests   # currently 220 tests
```

Suites: `test_detection`, `test_misidentification`, `test_assignments`, `test_dates`, `test_proxy_scan`, `test_reorg_safety`, `test_safety`, `test_longtail`, `test_iphone`, `test_canon_cinema`, `test_in_camera_proxies`. The audit findings, implementation plan, and coverage map live in `docs/audit/` (`AUDIT-FINDINGS.md`, `IMPLEMENTATION-PLAN.md`).

## Distribution (Phase 3 — not yet implemented)

- Signed + notarized DMG with drag-to-install
- Sparkle 2 for auto-updates
- GitHub Releases for hosting
- Apple Developer ID: available (josh has an Apple Developer account)
