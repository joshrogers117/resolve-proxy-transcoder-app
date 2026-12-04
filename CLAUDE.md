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
│   ├── ContentView.swift                # Step router + Profiles / Organize sheets
│   ├── Shell/                           # AppShell (toolbar: Resolve pill, Open Folder, Profiles), status views
│   ├── DesignSystem/                    # Spacing/Radius/Chip/SectionCard/FlowLayout/Format helpers
│   ├── Debug/SnapshotRunner.swift       # `--snapshot-dir <dir>`: 2x PNGs of every screen with sample data, then quit
│   ├── Models/
│   │   ├── AppState.swift               # @MainActor @Observable — all app state, auto-preflight, recent folders
│   │   └── OutputProfile.swift          # Output profile / profile check / render option models
│   ├── Services/
│   │   └── PythonBridge.swift           # Subprocess manager, reader thread, request correlation
│   └── Views/
│       ├── MainUtilityView.swift        # The one window: idle drop zone + recents, or loaded folder + pinned Start bar
│       ├── CardsSection.swift           # Source folder header, card list (include/status/review), card inspector sheet
│       ├── SettingsSections.swift       # Output (profile + spec pills + codec status), Destination, Issues
│       ├── ReviewAssignmentView.swift   # Needs-review / blocked rows used by the Organize sheet
│       ├── ReorganizeView.swift         # Organize sheet: plan preview, tree, conflicts; reorg progress + completion
│       ├── OutputProfilesEditor.swift   # Sheet: create/edit/choose output profiles (codecs from Resolve)
│       ├── RenderProgressView.swift     # Progress bar, timeline list, cancel
│       └── ResultsSummaryView.swift     # Per-timeline results, Retry Failed, Done (back to the folder)
└── Resources/
    └── PythonBridge/
        ├── bridge.py                    # JSON-RPC bridge (threading for render + interrupt methods)
        ├── detectors.py                 # Per-brand camera detector modules (evidence-fusion architecture)
        ├── output_profiles.py           # Render format/codec/bitrate profiles: validation, Resolve matching, storage
        ├── proxy_verify.py              # Is a proxy file finished (QuickTime moov / MXF footer), and how long
        ├── media_probe.py               # Scan-time size/fps/duration/codec/audio from QuickTime/MP4 headers + Sony/Canon XML sidecars (stdlib)
        ├── models.py                    # Shared constants (VIDEO_EXTENSIONS, GENERIC_ECOSYSTEM_LABELS…), sanitize_label, dataclasses (MediaClip, CardInfo, ReorgPlan…)
        ├── resolve_backend.py           # Resolve connection, read_clip_properties, timelines, render_proxies + _post_render_cleanup, write_render_log
        └── resolve_proxy_transcode.py   # Core engine (scan, preflight, proxy dirs, reorganize); re-exports models + resolve_backend
```

## Build & Run

```bash
cd ProxyTranscoder
xcodegen generate          # Regenerate .xcodeproj from project.yml
xcodebuild -scheme ProxyTranscoder -configuration Debug build
```

Or open `ProxyTranscoder.xcodeproj` in Xcode and Cmd+R.

Requires: Xcode, macOS 14+, DaVinci Resolve Studio (must be running for preflight/render; bundles `ResolvePython` on Resolve 20/21+, falling back to system/Homebrew Python 3 on older versions).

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
- `DJIDetector` / `PanasonicDetector` / `GoProDetector` / `NikonDetector` / `AtomosDetector` (shared `_HeaderBrandDetector`) — brand text from ONE cached read of `moov/udta`, `moov/meta`, track `udta` and handler names (`_read_quicktime_brand_info`; never `mdat` or sample tables). A brand marker is strong ecosystem evidence; a model only when a model string is present (else the bare ecosystem label → review). Extras: DJI `DJI_0001`/`DJI_<14 digits>_0001_D` filename (inferred; strong with a same-stem telemetry `.SRT`), Panasonic P2 `/CONTENTS/VIDEO/*.MXF` (model from `CONTENTS/CLIP/<clip>.XML`; the card is the folder holding `CONTENTS/`, card_id from that folder name; scan prunes `CONTENTS/{AUDIO,CLIP,ICON,VOICE}` and skips `CONTENTS/PROXY` as in-camera proxies), LUMIX `DCIM/1xx_PANA`, `/PRIVATE/AVCHD/` (inferred only, other brands use it; `.mts` isn't scanned), GoPro `FIRM` atom + `GX/GH/GP/GOPR` filename (inferred), Nikon `.nev` (definitive) with NIKON-prefixed model keys (`NIKON Z6_3` → Z6III). All stand down on Apple-device files; Atomos also on Blackmagic-marked files and needs an `ATOMOS` maker marker (Ninja/Shogun/Sumo alone are words). Brand text skips user-text / XMP atoms (`XMP_`, `©nam`, `©cmt`, `©des`, `desc`, …) and keys-style meta values other than make/model/software-like keys, so an NLE export or a clip title never claims a camera.
- `FujifilmDetector` / `Insta360Detector` (also `_HeaderBrandDetector`) — Fujifilm needs a `FUJIFILM` maker marker (strong; `X-H2S` → XH2S, `GFX100 II` → GFX100II, …) and stands down on Apple-device, Blackmagic-marked and NIKON-marked files. Insta360: `.insv` is definitive (in `VIDEO_EXTENSIONS`), `.mp4`/`.mov` need an `Insta360` marker (strong); labels keep the full name (`Insta360 X4`, `Insta360 Ace Pro 2`); stands down on Apple/Blackmagic. Without a model both stay the bare ecosystem label → review. Insta360 `.LRV` files are in-camera proxies like GoPro's.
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
5. **Apple QuickTime keys** — `.mov`/`.mp4` with `com.apple.quicktime.make/model` keys → `Apple` ecosystem, `iPhone`/`iPad` label. A plain `.mov` with no keys (re-encoded phone clip) stays unclaimed by `classify_media_file`.

**Catch-all unidentified video** — `classify_media_file` stays pure (None when nothing claims a file). `scan_input_folder` turns an unclaimed file in `VIDEO_EXTENSIONS` (except `.dng`, which stays with the photo rules / unclassified net) into `camera_type="Unknown"`, label `"Unidentified"`, confidence `unresolved`. All of a folder's unidentified clips are ONE card (card_id from the folder), always `needs_review` with `review_reason="unidentified-camera"`. It proxies normally (`{Folder}_Proxy`); reorganize never moves it until the user assigns a label. In the planner (`_unidentified_card_layout`): an unidentified card inside another card's folder rides along with that card (warning, no own move/review item); one whose folder CONTAINS other cards is blocked (`unidentified-video`). Its folder is a video card path, so audio/photo walk-ups can't engulf it.

**Model refinement is integrated into evidence collection:**
- During scan: each detector collects sidecar evidence (ALE for ARRI, XML/MIF for Canon, MEDIAPRO.XML for Sony, CRM headers for Canon CRM)
- During preflight: `add_resolve_evidence()` adds Resolve's `GetClipProperty()` camera metadata as a second-pass evidence source. Falls back to raw camera string for unknown models not in the MODEL_MAP.

**Confidence levels:** `definitive` > `strong` > `inferred` > `unresolved`. Conflicts (multiple camera types at same confidence) produce `conflicting` with candidates list.

### In-Camera Proxies (never transcoded)

Bodies that record a proxy alongside the original stamp it with the same make/model, so every detector would claim it as a second set of originals. `in_camera_proxy_reason(path)` in `detectors.py` (pure path check) recognizes them:
- **Canon** C400/C80/C50: `<clip>_CANON_Proxy.MP4` (+ .XML/.CPF) — verified on real cards; the original's NewsML XML lists it as `rendition="rnd:lowRes"`. DITs offload the proxy SD card into a flattened sibling such as `CanonF_0001_InCamProxy`.
- **Sony** XAVC `M4ROOT/SUB/C0001S03.MP4`, XDCAM `XDROOT/Sub/` (no `/M4ROOT/CLIP/` marker, but MEDIAPRO.XML would otherwise claim them).
- A file directly in a folder whose name ENDS in a proxy word (`Proxy`, `Proxies`, `…InCamProxy`, `A001 Proxy`) — Blackmagic's `Proxy/` layout and DIT offload folders.

- GoPro `.LRV` / DJI `.LRF` low-res files (`IN_CAMERA_PROXY_EXTENSIONS`, checked by extension). Purity checks treat them as VIDEO.

`scan_input_folder` skips them before classification and records the skip (`get_scan_in_camera_proxies()` → bridge `scan` result `in_camera_proxies` → "N in-camera proxies skipped" in the scan sidebar), so leaving them out is never silent. `in_camera_proxy_source_stem()` maps a proxy back to its original's stem (used by the reorg companion check).

### Needs-Review Confidence Gate

The engine no longer blindly trusts `detection.camera_label`. `_evaluate_card_review(card)` (called during scan after grouping) flags a card `needs_review` — **and the planner EXCLUDES needs-review cards from auto-moves** — when ANY of:
- detection confidence is `conflicting`, or below `strong`/`definitive`;
- the label is a bare generic ecosystem token (`GENERIC_ECOSYSTEM_LABELS` set: `RED`, `Blackmagic`, `Canon`, `Canon_MXF`/`MP4`/`CRM`, `Sony`, `ARRI`, `Apple`, `DJI`, `Panasonic`, `GoPro`, `Nikon`, `Atomos`, `Fujifilm`, `Insta360`, `Photo`, `Unknown`, `Unknown_Recorder`, `Unidentified`) — we can't safely name a model folder;
- the label is single-letter / junk (e.g. a Resolve "Camera A" unit letter — never a real model);
- its clips disagree on refined model (distinct per-clip `camera_type`).

Each flagged card carries `review_reason`, `suggested_label`, and `candidates` for the UI. Every `apply_card_assignments` call first restores each card to its snapshotted detected identity (`snapshot_card_identity` after scan and after preflight refinement) and clears date/confirm, so a withdrawn label or date really goes away. Assignment entries are `{source, camera_label?, date?, confirm?}` and work on ANY card (rename a confident `FX6` → `FX6_A`): `date` (`YYYYMMDD`/`YYYY-MM-DD`, validated by `parse_date_override` → `_parse_valid_date`) overrides the card's shoot date and its companion moves; an invalid date BLOCKS the card (`invalid-date-override`). A date-only entry doesn't clear `needs_review`. Audio/photo folders take the same label/date overrides keyed by their plan source path. Resolution is via user **camera assignments**: `apply_card_assignments(cards, assignments)` keys choices by **card source path** (not `card_id`, which collides across offloads), runs `sanitize_label` on the user's label, clears `needs_review` for assigned cards, and collision re-checks run again after assignment so an assignment that creates a new collision still ends up blocked. Assignments flow Swift → bridge → `build_reorganize_plan` / `execute_reorganize` / render. A card blocked for a NON-identity safety reason (unclassified-media / contains-video) requires explicit `confirm=true`, not just a label.

### Label Sanitization

`sanitize_label(label, fallback)` — any camera/recorder label that becomes a destination path component passes through here first (header/metadata/Resolve-derived labels are untrusted). It strips path separators and `..` traversal, removes ASCII control chars, collapses whitespace to `_`, charset-restricts to `[A-Za-z0-9 _.+-]`, trims, caps to 40 chars, and falls back to the ecosystem token if the result is empty. Labels can never become path traversal or overlong folder names.

**Detector caches** are stored in a shared `context` dict passed through the scan, not module-level globals. This includes ALE file cache, ALE directory cache, MIF cache, and Blackmagic MOV cache, plus `_current_file_head` (single-entry: the 128–512 KB head of the file being classified, shared by the Blackmagic/Canon/Sony/ARRI header readers via `_read_file_head`) and `qt_moov_cache` (top-level `moov` location shared by the QuickTime keys/brand readers and `media_probe`). Header scanners call `_head_may_contain(data, tokens)` before their 3-way ascii/utf-16 decode: a SOUND bytes pre-check (False only when no decoding could contain a token, lone-surrogate joins included), so skipping the decode never changes a result. ARRI's look-context regex runs only when a model was found (it is diagnostics only).

**Model maps must be ordered longest-first** to prevent substring shadowing (e.g., "ALEXA Mini LF" before "ALEXA Mini", "V-RAPTOR XL" before "V-RAPTOR"). Model maps live inside each detector class as `MODEL_MAP`. Longest-first only protects against keys that ARE in the map, so Canon matching and the shared Resolve matcher also go through `_model_key_in`: a key ending in a digit can't match when another digit follows (`EOS C50` ≠ `EOS C500`, `EOS C70` ≠ `EOS C700`, `EOS R5` ≠ `EOS R50`). A trailing letter still matches (`ILME-FX6V`).

### Card Identity

Cards are grouped by `(camera_label, card_id, card_folder)` — the `card_folder` component prevents merging separate offloads that share a reel ID. Collision detection flags when multiple cards share `(camera_type, card_id)` from different folders, adding `offload_index` and `collision_warning` to the card.

### Proxy Status Detection (per-card scoping)

Proxy folders are derived through **one shared helper** — `derive_proxy_dir` / `_assign_proxy_dirs` / `_proxy_base_dir` / `_resolve_proxy_subfolders` — used identically by detection, cleanup, AND render, for **both** sibling and custom-root output modes. Disambiguation is **collision-aware**: cards sharing a camera-type `_Proxy` folder get per-card subfolders ONLY when their proxy filename stems actually overlap (casefolded union of `_acceptable_proxy_stems`); cards with disjoint filenames (e.g. ARRI reels, which embed the reel in every clip name) share the flat per-camera folder that editors expect. Because detection, cleanup, and render all agree on the directory and are stem-scoped, `cleanup_partial_proxies()` can never delete another card's proxies.

`output_mode` / `output_base` now thread all the way into preflight (not just render), so existing-proxy detection runs against the ACTUAL chosen destination.

**Per-clip state** (`MediaClip.proxy_state`): `ok` (usable proxy), `bad` (a same-name file that isn't usable; reason in `proxy_problem`, e.g. "A001C003.mov has no movie index (moov), so the render didn't finish") or `missing`. A proxy is usable only if ALL of: `>= 8KB` (`_MIN_PROXY_BYTES`); mtime `>= source` mtime minus a camera-clock skew tolerance (`_PROXY_MTIME_SKEW_TOLERANCE_SEC`, 26h; future source mtimes are ignored as unreliable); a **finished container** (`proxy_verify.probe_proxy`: QuickTime/MP4 has every top-level atom intact, a `moov` index, `mdat` and a video track; MXF has a footer partition via the Random Index Pack); and, once preflight has read the source length from Resolve, the **same length** (`duration_matches`: within max(3 frames, 0.5%, 0.15 s)). A crashed or stopped render leaves a same-name file big enough to pass a size check; these checks catch it. Any proxy extension counts (a finished `.mxf` from another profile covers the clip). Card status:
- `"complete"` — every clip ok → skipped
- `"partial"` — some clips have a proxy file → **resume**: only clips that aren't ok render; usable proxies are kept
- `"none"` — no proxies found

**Preflight only reads** — it deletes nothing and no longer drops finished cards from the bridge's card list (a re-check after a destination change still lists them). It reports `clips_to_render` / `clips_proxied` and per-card "N of M already have proxies" / "K unusable, replaced at render start" warnings; the estimate covers only clips that will render.

**`prepare_render(cards, scan_dir, mode, base)`** (bridge `render` and CLI) runs at render start: assigns proxy dirs over the FULL card set, re-detects (files may have changed since preflight), `remove_unusable_proxies()` deletes only `bad` clips' files (card-folder + stem scoped), and builds timelines from clips that aren't ok (`build_timeline_specs(clip_filter=..., final_dirs=True)`). Each spec carries `proxy_dir` from its card's `derive_proxy_dir` with `proxy_dir_final=True`, and `render_proxies` keeps it instead of re-deciding subfolders from only the specs being rendered — that re-decision used to drop a new card's collision subfolder when the overlapping card was already finished, so it rendered into the shared folder and never got detected. `cleanup_partial_proxies()` (delete all of a card's stem-matching proxies) still exists, scoped the same way, but nothing calls it now.

**Custom-root conflicts** — in `custom_root` mode a same-name file that is a FINISHED container failing only length / fps / age is another shoot's proxy: `clip.proxy_conflict=True` (state stays `bad`, `card.proxy_conflict_count`), never deleted by `remove_unusable_proxies` and never rendered (`clip_will_render`) unless `force_rerender` (staged, verified, swapped in). **Flat owner** — `_keep_flat_proxy_owner`: when cards collide in one `_Proxy` folder and exactly one already has usable proxies flat there (and none in its subfolder), it stays flat; only the newcomer gets a subfolder.

**`UseUniqueFilenames` is `False`** — collision-aware per-card subfolders already prevent cross-card filename collisions, and keeping source stems intact keeps post-render stem verification accurate.

## Footage Reorganization Design

**Reorganizes DIT-offloaded drives into a standard folder structure** before proxy transcoding. Target structure:
```
{job_name}/{YYYYMMDD}/Videos/{CameraModel}/{CardFolder}
{job_name}/{YYYYMMDD}/Audio/{RecorderModel}/{CardFolder}
{job_name}/{YYYYMMDD}/Photos/{CameraModel}/{PhotoFolder}
```

**`folder_template`** (`build_reorganize_plan`, bridge `reorganize_plan`; remembered in `_state["reorg_folder_template"]` so execute rebuilds the same layout, and execute refuses a different one): `standard` (above, default), `date_only` (`{scan}/{date}/{media}/{camera}/{card}`, root_path = scan folder), `camera_first` (video `{job}/{camera}/{date}/{card}`, audio/photo `{job}/{media}/{model}/{date}/{card}`). Unknown names raise `ValueError`.

**Execute safety extras** — only parent chains of moved sources are swept when emptied (`_remove_emptied_source_parents`), never pre-existing empty folders; an existing not-undone log's `done` moves are kept at the front of a new run's log (`_prior_reorg_log`), so undo reverses both runs; undo flips restored records to `undone` and a clean undo marks the log `undone: true` (`detect_reorg_log` skips it). Job names go through `sanitize_job_name` (one path component); sound-report CSVs are read with `csv.reader`; OffShoot MHL labels go through `sanitize_label`. A moved card whose sibling `_Proxy` folder has proxies adds a plan warning (the folder stays behind). Sony/structural folders (`STRUCTURAL_FOLDER_NAMES`: `CLIP`, `M4ROOT`, …) are never a card_id; the card folder's name is used.

**Plan → Execute → Undo workflow:**
1. `build_reorganize_plan()` computes all source → destination mappings without moving anything
2. `execute_reorganize()` moves folders via `os.rename` (atomic, same-filesystem only), writing a crash-safe transactional `_reorganize_log.json` (see below)
3. `undo_reorganize()` reads the log and reverses moves, recreating only the directories the reorg created

**Crash-safe transactional log** — `_reorganize_log.json` is **VERSION 2** (`REORG_LOG_VERSION = 2`). The FULL planned move list is written (`status="in_progress"`, every move `pending`) and fsync'd BEFORE the first `os.rename`. Each move flips `moving` → `done`/`failed`, and a `created_dirs` list tracks directories the reorg made. Every log write is atomic: temp file in the same dir → `flush()` + `os.fsync()` → `os.replace()` → directory fsync, so on-disk state is always a complete previous-or-next version, never a torn write. `undo_reorganize` runs from a partial/`in_progress` (or `failed`/`complete`/`cancelled`) log, reverses only `done` moves in reverse order, REFUSES to clobber an occupied source, and recreates only `created_dirs`. It also reads VERSION 1 logs (falls back to `cleaned_dirs`).

**Collision handling — BLOCK, don't auto-suffix.** Duplicate destinations are detected with **case-insensitive keys** (`os.path.normcase` + `casefold` so case-only variants collide on APFS/HFS+) and reported as `ReorgConflict` (`conflict_type`: `duplicate_card`, `duplicate_report`, `cross_type`). `duplicate_card` / `cross_type` / offload-identity collisions are **BLOCKED** (added to `plan.blocked`, excluded from executable `plan.moves`) for user disambiguation — they are NO LONGER silently auto-suffixed. Only the harmless `duplicate_report` case auto-suffixes. **Self-nested moves** (destination inside the source) are blocked (`_is_self_nested_move`). An **unclassified-media safety net** blocks folders containing unknown media from being engulfed by the audio/photo walk-ups (surfaced as `plan.blocked` with reason `unclassified-media` / `contains-video`).

**Photo folder detection** — `_find_photo_folders()` finds folders containing photo files (`.cr2`, `.arw`, `.heic`, `.jpg`, etc.) in known structures (DCIM) or standalone. Photos are reorganized under `Photos/` but never proxied. The photo `card_root` is scoped to the DCIM/photo subtree (not an over-broad parent), and a `.dng` only counts as a photo when it sits under a `/DCIM/` ancestor (otherwise it's treated as foreign media, not a photo). A photo move never overlaps a video card (#38): stills in (or below) a video card folder ride with the card; a photo root containing a video card is scoped down to the photo folder, or skipped.

**Report folder detection** — only moves card-level `_Reports` siblings (e.g., `CanonA_0003_Reports`), not DIT wrapper-level reports (e.g., `B001_jobname_date_Reports`). The wrapper reports belong to the offload job, not the camera card.

**In-camera proxy folders travel with their card** — `_in_camera_proxy_companions()` adds a move for any SIBLING folder of the card that holds ONLY in-camera proxies of THIS card's clips (+ sidecars), e.g. `CanonF_0001_InCamProxy` → `{date}/Videos/C400/CanonF_0001_InCamProxy`. A DIT suffix is kept on the cleaned card name; a generic name (`Proxy`) becomes `{card}_InCamProxy` — never `{card}_Proxy`, which is the app's render-output convention. A proxy folder that matches no card (or holds anything else) is left in place. In-camera proxies are never "unclassified media", but purity checks still count them as VIDEO so audio/photo walk-ups can't engulf them. Companion moves (`_Reports` and proxy folders) are blocked together with their card when the card's move hits the duplicate-destination net.

**Audio/photo subtree-purity safety** — the recorder model is derived ONLY from the card's own name + immediate-child names (+ on-card marker files like MHL/CSV sound reports), NEVER from ancestors / job / volume. Audio and photo walk-ups never adopt a subtree that contains video or unclassified media — `_check_subtree_purity()` descends into `*_Proxy` and hidden dirs so an impure subtree can't sneak past. Impure ancestors/roots are surfaced as `plan.blocked` rather than engulfed.

**MP3 companion card detection** — audio recorders like the Sound Devices 833 write MP3 copies to a second SD card. These folders contain only `.mp3` files and lack recorder clues in their path. They're matched to a known recorder by **clip stem / reel overlap** (the WAV and its MP3 mirror share the same scene/take stem) — NOT by date — and labeled `{recorder} MP3` (e.g., `833 MP3`). Recorders on the day before/after count too (#30, clock drift across midnight), but only on stem overlap, and the mirror is filed under the WAV card's date. Ambiguous/no-overlap companions stay `Unknown_Recorder`.

**Job name inference** — strips common DIT suffixes like "Backup", "Master", "Copy" from volume names. When the input is a subfolder of a volume (e.g., `/Volumes/BACKUP/ado_5982_paypal-webinar`), checks the folder's own name first. Falls back to searching children.

**Anti-nesting** — when the detected job name matches the input folder name, `root_path = input_dir` (no nested job folder). `scan_path` is stored in the plan to decouple cleanup walk from `root_path`. This handles template-structured drives where the scan target IS the job folder.

**Camera clock-reset warnings** — `_select_card_date()` returns the automatic date plus its two signals. When a card has no date override and its clip-filename date is more than 90 days (`_CLOCK_RESET_THRESHOLD_DAYS`) from its nearest dated ancestor folder (Venice 2 bodies boot at `220101`, so `A001C001_2201011U.mxf` inside `20261028/`), the plan gets a `plan.date_warnings` entry `{source, card_id, camera_label, detected_date, suggested_date, reason}` and a `plan.warnings` line. Advisory only: the clip date still routes the card until the user sets a `date` assignment, which clears the warning.

**Already-organized folders** — a video/audio/photo folder whose planned destination equals its current path (re-run on an organized tree) gets no move and no self-nested block; it increments `plan.already_organized_count` (serialized in `to_dict()`). Companions (`_Reports`, in-camera proxy folders) already in place are skipped too.

**Date extraction (validated)** — all date tokens are validated by `_parse_valid_date(y, m, d)`: a real calendar date with year in `[2000, now+1]`. Tokens are matched only at non-digit boundaries so serial numbers, resolutions (`3840`), and phone numbers can't be mistaken for dates; 2-digit years map to `20YY` then validate. Per-card priority: (1) earliest VALID clip-filename date after outlier removal — `_select_date_after_outlier_removal` drops candidates more than 3 days from the median, discarding a single battery-reset / mis-clocked clip; (2) else the nearest VALID ancestor folder-name date; (3) last resort, earliest mtime across ALL clips. A card's `_Reports` move reuses its video move's date.

**Nikon DCIM cards** — `_find_card_folder` anchors `Nikon` media at the ancestor holding `DCIM/` (like `Canon_MP4`), so a hybrid card (NEF/JPG stills + MOV in `DCIM/1xxNZ…/`, plus `NIKON/`) is ONE card that moves whole with its `_Reports`; the stills ride along (#38), no separate photo move. Its card_id is the card root folder name (cleaned), so `100NZ8` + `101NZ8` don't split into two cards on one folder.

**DCIM offloads on different days** — the offload-identity block normally stops two cards sharing `(camera_type, card_id)`. `_dcim_offloads_on_distinct_dates` lifts it ONLY when every card in the group is DCIM-style (`_is_dcim_style_card`: card_id like `100CANON`/`118NZ7_2`/`DCIM`, or clips under `/DCIM/`) AND each has a known, distinct date (user override or automatic). Same date, unknown date or any cinema card (two `A001` reels on different days) stays blocked; real destination collisions are still caught by the duplicate-destination net.

**Card name mismatch detection** — when a DIT folder name follows the `{Letter}_{Model}` pattern (e.g., `A_C400`) and the embedded model doesn't match the CRM/XML-detected camera, the folder is renamed to the card_id (e.g., `A001`). Correctly labeled folders are kept as-is.

## Output Routing

Two modes for proxy output, selectable at preflight:
- **Sibling** (default): `{CameraFolder}/../{CameraFolder}_Proxy/` — proxies next to source
- **Custom Root**: `{CustomPath}/{CameraFolder}_Proxy/` — for LucidLink or other destinations
- `_find_camera_type_folder` never walks above the scanned folder (`CardInfo.scan_root` / `scan_root=` param); Unidentified cards anchor on their own folder like Apple ones; a camera folder that is a volume root gets its `_Proxy` folder inside it.
- **Cardless iPhone/iPad folders** (ecosystem `Apple`): the folder name is NOT a camera name, so the `_Proxy` leaf is `{label}_Proxy` (`iPhone_Proxy`) placed **next to the source folder** (`{SourceFolder}/../iPhone_Proxy/`, or `{CustomPath}/iPhone_Proxy/`). Implemented as the `base_name` override of `_proxy_base_dir` via `_proxy_base_name_for`; `_find_camera_type_folder` anchors on the source folder itself (never walks up to `Videos/`). Collision-aware subfolders still apply when two phone folders share filenames.

The `output_mode` / `output_base` parameters flow from Swift → bridge.py → preflight AND `render_proxies()`. Both modes resolve their `_Proxy` directory through the single shared `_proxy_base_dir` / `derive_proxy_dir` helper (see Proxy Status Detection), so detection, cleanup, and render always agree on the destination.

## Output Profiles (render format / codec / bitrate)

Render settings come from an **output profile**, a flat JSON object defined in `output_profiles.py` (and mirrored by `OutputProfile` in Swift): `format`, `codec` (+ `codec_label`), `bitrate_mode` (`auto` = the original 8–20 Mbps resolution/fps ladder, or `fixed` kbps; no quality-word mode, Resolve 21.2 refuses every `VideoQuality` word), `encoding_profile` (H.264/H.265 only), `resolution` (`source`/`half`/`quarter`, aspect and even dimensions kept), `audio_codec` (`auto` = AAC with H.264/H.265 in MOV/MP4, else Resolve's PCM default).
- **v2 fields** (all default to the old behaviour, so old saved files load unchanged): `resolution` also `fit_1080p` / `fit_720p` / `custom` (`max_width`/`max_height`, even 64..8192; scale DOWN only, aspect kept, even dims), `audio_channel_mode` (`same_as_source` / `mono_tracks` / `stereo` / `none` → `ExportAudio=False`), `audio_bit_depth` (PCM only), `audio_sample_rate`, `filename_prefix`/`filename_suffix` (`[A-Za-z0-9._-]{0,32}`, no `..`), `data_burn_in`, `color_space_tag`, `gamma_tag`. Each optional Resolve setting is its own `SetRenderSettings` call; a refusal is a warning. `VideoQuality` stays the LAST call.
- **Prefix/suffix naming**: Individual Clips mode can't add one, so `render_proxies` renders such a profile into `{proxy_dir}/.ptx_staging_{timeline}_{spec_index}_{hash(card_folder,timeline)}/` (unique per job, so same-named timelines never share one) and `_post_render_cleanup` `os.replace`s each VERIFIED file to `{prefix}{stem}{suffix}{ext}`, deletes unverified leftovers and removes the staging folder (only with `auto_render`). `_acceptable_proxy_stems(clip, profile)` accepts plain AND renamed stems; `profile` is threaded through detection, `remove_unusable_proxies`, preflight and `prepare_render`.
- **Timeline/audio**: frame rate (`_format_resolve_fps`) and size go on the PROJECT first, then each timeline is made with `CreateEmptyTimeline`, given size + rate while EMPTY, made current and filled with `AppendToTimeline` (`CreateTimelineFromClips` fallback). If `GetSetting("timelineFrameRate")` reports a rate more than 0.01 fps off the source, the job is not queued. `_set_setting` tries `SetSettings({k: v})` then `SetSetting(k, v)`; `mono_tracks`/`stereo` call `MediaPoolItem.SetAudioMapping` (from `build_audio_mapping`) before the timeline exists; missing API / refusal = result warning. `project_mode="reuse"` renders in one "Proxy Transcoder" project (old jobs cleared). `read_clip_properties` reopens the user's previous project after deleting its temp project. Post-render, a QuickTime/MP4 proxy with no sound track for a clip that has audio is a result warning (`ProxyProbe.audio_tracks`).
- **Built-ins** (`builtin.*`, read-only): H.264 auto (the default, and exactly the app's original hard-coded settings), H.265 auto, ProRes 422 Proxy, ProRes 422 LT, ProRes 422 Proxy (1080p) (fit 1080p, PCM 24-bit/48 kHz, `_Proxy` suffix), H.264 1080p (_Proxy). **User profiles** + the selected id live in `~/Library/Application Support/ProxyTranscoder/output_profiles.json` (`PROXY_TRANSCODER_PROFILES` overrides; atomic writes; all-or-nothing save; an unreadable file is moved aside, never lost). Copy that file to share profiles between machines.
- **v3 fields** (Phase A, default to the old behaviour): `audio_channel_mode` also `ch1_2_mono` (mapped like `mono_tracks`, see `MAPPED_AUDIO_CHANNEL_MODES`); `lut_mode` (`none` / `sidecar` = the camera's per-clip `{stem}*.cube` beside the clip via `find_sidecar_lut` / `custom` + `lut_path`, `.cube/.3dl/.ilut/.olut`) applied by `_apply_luts` to the timeline's clips (a LUT problem is a warning, never stops the job). Resolve's `SetLUT` only takes LUTs in its LUT folder (`_resolve_lut_root()`, `PROXY_TRANSCODER_LUT_DIR` overrides; tests set it hermetically in `tests/__init__.py`), so `LutStager` passes folder-relative paths through and copies external LUTs to `<lut root>/_ProxyTranscoder/<run_id>/`, refreshes the LUT list once, and `render_proxies` removes the run folder in `finally` after an auto_render (queue-only runs keep it); `scale_mode` (`fit` keeps the source aspect, `pad` renders the exact box with letterbox/pillarbox via `_apply_pad_scaling`). Post-render verification also checks the proxy frame rate (`proxy_verify.fps_matches`), and scan metadata falls back to Sony `{stem}M01.XML` / `MEDIAPRO.XML` / Canon NewsML sidecars (`media_probe.probe_sidecar_metadata`) for MXF.
- **Untrusted data**: `normalize_profile()` validates everything. Only containers that write ONE source-named file per clip are allowed (QuickTime, MP4, MXF OP1A); image sequences, MXF OP-Atom and MKV are rejected. A user id can't claim the `builtin.` prefix, and a built-in id sent from Swift always resolves to the built-in definition.
- **Codecs come from Resolve, not hard-coded.** `resolve_against()` matches the profile to `GetRenderFormats()` / `GetRenderCodecs()` tolerantly (exact id, normalized id, or normalized description), so a Resolve with different ids still matches. The bridge `render_options` method feeds the editor's pickers. Built-in codec ids were checked against live Resolve 21.2 on the Mac Studio (2026-11-10): ProRes 422 Proxy is `ProRes422P`, LT `ProRes422LT`, H.264 `H264`, H.265 `H265`; QuickTime is `mov`, MXF OP1A `mxf_op1a` (OP-Atom is plain `mxf`, rejected). `FrameRate` is only accepted when it matches the current timeline's rate, which render_proxies sets to the source fps first.
- **Render robustness**: no render project → `RuntimeError` (never an empty success); `TargetDir` is its own `SetRenderSettings` call and a refusal is fatal for that job; `FrameRate` is omitted when unknown; the wait loop polls `cancel_check` every tick (calls `StopRendering`), survives API errors, and verification runs only once Resolve reports it stopped (`_wait_render_stopped`); clips already in a reused bin are matched by File Path (`_merge_existing_bin_items`); `read_clip_properties` always deletes its temp project and reopens the user's (try/finally); bridge `render` always returns `cancelled`.
- **Fail-safe**: preflight returns `profile_check` (`ok` / `unverified` / `error`; `error` blocks render). `render_proxies` re-checks before creating the project (`ProfileError` → nothing created). Per job, `apply_to_project` reads back `GetCurrentRenderFormatAndCodec()`, and a job whose format/codec Resolve didn't take is **not queued**. Refused audio/encoding/bitrate settings become `RenderResult.warnings` (shown in results). ProRes/DNx never get `VideoQuality`. `UseUniqueFilenames` is always False and frame rate always follows the source, whatever the profile.
- **Extensions**: detection and cleanup accept every proxy extension (`PROXY_OUTPUT_EXTENSIONS` = .mov/.mp4/.mxf), so switching profiles never makes a proxied card look un-proxied. Post-render verification counts only the job's own extension (`RenderResult._output_extensions`).
- **Estimate**: `estimate_output_gb()` uses kbps for H.264/H.265 and published ProRes/DNxHR data rates scaled by pixels × fps; PCM vs AAC audio.
- **Flow**: Swift sends the selected profile as `output_profile` to `preflight` and `render`. Switching profile at preflight calls `check_output_profile`, which redoes the codec check, estimate and disk-space error (plus `clips_to_render`, `clips_proxied`, `skipped_cards`, `cards`) for the cards preflight left, WITHOUT re-running preflight (that touches files). Preflight's `errors` exclude `space_error` and the profile check; Swift's `PreflightResult.blockingErrors` / `isReady` combine them. The editor opens from Preflight ("Edit Profiles…") or the app menu ("Output Profiles…", ⌘,).

**Fast destination refresh / card selection** — bridge `refresh_destination` (params `output_mode`, `output_base`, `output_path`, `output_profile`, `selected_sources`, `force_rerender`) re-runs `run_preflight_checks` (proxy dirs over ALL cards, existing-proxy detection, write test, free space, estimate) plus the codec check against an already-connected Resolve — no temp project, no media import — and returns the preflight shape. `selected_sources` (card source paths; None/omitted = all) and `force_rerender` thread through `preflight`, `refresh_destination`, `render`, `run_preflight_checks` and `prepare_render`; proxy subfolders are always assigned over the full card set so they never shift with the selection. `force_rerender` renders every clip of the selected cards without deleting usable proxies first: `render_proxies(force_rerender=True)` always renders into the staging folder and only verified files `os.replace` the old proxies, so a failed re-render leaves them intact and an old proxy never verifies as new output (unstaged, files older than `_render_started_at` are rejected). A job with no verified clip is `success=False` with an error. `render` falls back to the last preflight/refresh selection when the keys are omitted. A new scan resets it, along with the destination (`output_path`/`mode`/`base`, free space, `preflight_done`) and the reorg plan/assignments/template, and records `scan_path`, which preflight, refresh and render all use as the source path. `reorganize_execute` with changed `assignments` rebuilds the plan and returns `replan_required` (with the new plan) if it has review/blocked items or its moves differ from the previewed ones.

**Speed caches** — `proxy_verify.probe_proxy` caches results by `(abspath, st_mtime_ns, st_size)` (bounded 4096, thread-safe, read errors never cached; `clear_probe_cache()` for tests). The bridge's `check_resolve` reuses the held connection when `GetVersionString()` answers (reconnects otherwise), and codec checks / `render_options` go through `_CachedRenderOptions` (`_state["render_options_cache"]`, keyed by Resolve version + project name, dropped on disconnect; only non-empty answers cached). `build_reorganize_plan` walks the tree once (`_walk_pruned_common`) and the audio/photo/unclassified finders replay it (`_replay_walk`, `walk_entries=None` keeps a live walk). The render wait loop polls every 0.5 s with monotonic-clock stall/timeout windows.

**Scan-time metadata + preflight cache** — `scan_input_folder` fills width/height/fps/duration/codec/audio channels for `.mov`/`.mp4` from `media_probe.probe_media_metadata` (None when unreadable). Resolve's `read_clip_properties` keeps those values when it reports nothing, and marks matched clips `resolve_props_read`. The bridge caches Resolve reads in `_state["clip_props_cache"]` keyed by `(path, mtime_ns, size)` (kept across scans), so re-running preflight only imports new/changed clips.

**Custom output validation** — when the user selects a custom folder, `validateCustomOutput()` checks directory existence, writability (via test file create/delete), and available disk space against the preflight estimate. The render button is gated by `canStartRender` which incorporates validation state.

## Key Technical Decisions

- **Engine modules** — `resolve_proxy_transcode.py` re-exports every name from `models.py` (constants, `sanitize_label`, dataclasses) and `resolve_backend.py` (Resolve connection, timelines, `render_proxies`, `_post_render_cleanup`, `write_render_log`), so `resolve_proxy_transcode.X` and `bridge.py` keep working. `models.py` imports nothing from the engine. `resolve_backend.py` reaches the engine-owned helpers (`_finalize_spec_proxy_dirs`, `_acceptable_proxy_stems`, `_proxy_problem`) at call time through `_engine()`, which the engine binds at the end of its module (`_bind_engine`) — no import cycle, and the CLI `__main__` run doesn't load a second engine. Patch a backend internal on `resolve_backend`, not on the engine (the engine name is only a re-export); `read_clip_properties` called from the bridge is patched on `bridge`.
- **`detectors.py` is the detection layer** — all camera model maps, sidecar parsing, and evidence collection live here. `resolve_proxy_transcode.py` imports `classify_media_file` from detectors. Do NOT add detection logic to the engine file.
- **`resolve_proxy_transcode.py` has DIVERGED from the original repo** — the scan logic was completely refactored (bottom-up recursive instead of top-down folder guessing). Both repos have the same refactored code but they are maintained separately.
- **`project.yml` is the source of truth for the Xcode project** — always edit `project.yml` then run `xcodegen generate`. Never hand-edit the .xcodeproj.
- **App sandbox is OFF** (`com.apple.security.app-sandbox: false`) — required to spawn Python subprocesses and access arbitrary file paths.
- **PythonBridge uses a reader thread** (not async I/O on FileHandle) — continuously reads stdout, dispatches responses by request ID. This allows concurrent requests (e.g., cancel during render).
- **Python bridge runs render in a thread** — main loop stays free to handle interrupt methods (cancel, check_resolve).
- **`_streaming_active` is set in the main loop before spawning any streaming thread** (render, reorganize, undo) — prevents TOCTOU double-execution. The main loop also clears `_cancel_render` / `_cancel_reorg` there (never the worker), and `_run_streaming` clears `_streaming_active` in `finally`. While streaming, the stdin loop never blocks: `cancel` / `cancel_reorganize` / `check_resolve` / `ping` / `get_log_path` / `output_profiles` answer at once, everything else gets JSON-RPC error `-32000` "Another operation is in progress". `_write_json` swallows a broken pipe (`_stdout_closed`). `bridge.log` is appended + rotated (2 MB × 2); `PROXY_TRANSCODER_LOG_PATH` overrides it and unittest never opens the real one.
- **Reorg runs on a NON-daemon thread with graceful teardown** — `bridge.py` keeps a `_reorg_thread` reference and installs a SIGTERM handler + `atexit` backstop (`_graceful_teardown`) that sets `_cancel_reorg`, lets the in-flight move finish, flushes the durable log, and joins the thread before exit. `cancel` works mid-reorg: `execute_reorganize` checks `_cancel_reorg` BETWEEN moves (never mid-rename) and flushes the log before honoring it. The transactional log makes an abrupt kill recoverable; this makes a graceful app-quit actually graceful.
- **Scan surfaces unreadable subtrees** — `os.walk(onerror=...)` records permission/I/O failures into `get_scan_warnings()` (instead of silently dropping that subtree's media) and the warnings are surfaced at preflight, so an incomplete scan is never reported as a clean success.
- **Card-level labels are refreshed after preflight** — when Resolve metadata refines clip camera types, the card's `camera_type` and `camera_label` are updated to match. Only overwrites if the card still has a generic classification (e.g., "Canon_MXF", not already "C400").
- **Render FPS uses Resolve's own ETA** — `frames_remaining / (EstimatedTimeRemainingInMs / 1000)`. Resolve 20 does NOT return `TimeTakenToRenderInMs`; only `EstimatedTimeRemainingInMs` and `CompletionPercentage`. Calculating from elapsed time underreports due to startup overhead.
- **Never `print()` to stdout in the Python engine** — all output to stdout is JSON protocol. Use `log.info()` (goes to stderr) for diagnostics. The `bridge.py` debug log file (`~/Library/Logs/ProxyTranscoder/bridge.log`, returned by the `get_log_path` RPC) is non-fatal — if it can't be created, file logging is silently skipped.
- **Timeline frame counts from Resolve API** — `timeline.GetEndFrame() - timeline.GetStartFrame()` after timeline creation. These include timecode offset but the difference is correct content frame count.
- **`read_clip_properties()` matches by full path** — imported Resolve items are matched back to `MediaClip` objects by `GetClipProperty("File Path")`, not filename. Falls back to filename matching only for single unambiguous candidates. This prevents duplicate basenames across offloads from overwriting each other's metadata.
- **Post-render verification is job-scoped and per clip** — `_post_render_cleanup()` checks each clip in `RenderResult._expected_clips`: a proxy with its stem and the job's extension must exist, be a finished container and match the source length. `output_clip_count` counts verified clips; the rest go to `failed_clips` ("file: problem", shown in the results; the next render retries exactly those). It never counts other files in the shared folder. `_post_render_cleanup` is called once in `render_proxies()` — bridge.py does NOT call it again.

## Known Design Issues

- **`clip.camera_type` holds a model label** (e.g., "C300Mk3") while **`card.camera_type` holds an ecosystem type** (e.g., "Canon_MXF") until preflight (or until a user assignment), then also becomes a model label. Same field name, different semantics. Be careful when using `camera_type` — check whether you need the ecosystem type or the display label. The `GENERIC_ECOSYSTEM_LABELS` set is what the review gate uses to tell "still a bare ecosystem type" from "a real model".
- **`CAMERA_STRUCTURES` dict is vestigial** — only used as a guard in the Resolve metadata fallback path. The real detection logic is in `detectors.py`.

## Related Projects

- **resolve-proxy-transcoder** (`/Users/josh/Developer/resolve-proxy-transcoder`) — Original Python-only version. Scan logic synced with this app.
- **dit-report** (`/Users/josh/Developer/dit-report`) — DIT Report Manager web app. Camera brand keyword lists (RED, ARRI, Blackmagic, Sony, Canon, DJI, Nikon, Apple sub-models) were referenced when building model maps here.

## Workflow States

`idle → scanning → ready → rendering → renderComplete → (Done) ready`, with `reorganizing → reorganizeComplete → (Continue) scanning → ready` from the Organize sheet.

There is no wizard. One compact window (~580×740): dropping a folder or choosing one (drop zone, recents, ⌘O) scans it at once and lands on `.ready`, which shows cards, output profile, destination and the Start button together. Preflight is automatic: `refresh_destination` right after the scan (and on every destination / selection / assignment / re-render change, debounced), then Resolve `preflight` in the background (`isSyncingResolve`) when Resolve is connected — also kicked off when Resolve connects later (`resolveSynced` tracks it per scan). Background results are dropped if a newer scan started (`scanGeneration`). `AppState(previewMode: true)` never starts the bridge or any task (snapshots). Recent folders (5) and the Resolve project mode (default `reuse`) persist in UserDefaults.

Any state can transition to `error`. The Resolve connection monitor runs every 5s, pauses during rendering.

Snapshots: `open -W -n <Debug>/ProxyTranscoder.app --args --snapshot-dir /tmp/ptx_snapshots` (launching via `open` lets the app activate, so accent colors paint; running the binary directly works but renders controls in inactive gray).

## Testing the Bridge Standalone

```bash
echo '{"id":1,"method":"ping","params":{}}' | python3 ProxyTranscoder/Resources/PythonBridge/bridge.py
# → {"id": 1, "result": "pong"}

echo '{"id":1,"method":"scan","params":{"path":"/path/to/cards"}}' | python3 ProxyTranscoder/Resources/PythonBridge/bridge.py
```

## Testing (synthetic-fixture harness)

A synthetic-fixture test harness lives in `tests/` (stdlib `unittest`). Tests build temp dirs with tiny stub media via `fixtures.py` — they **never touch real footage**. `write_proxy_file()` writes a minimal FINISHED container (QuickTime with a timed video track, or MXF with footer + RIP); `broken=` / `duration_sec=` simulate crashed, cut-off or short renders. Run:

```bash
python3 -m unittest discover -s tests   # currently 668 tests
```

Suites: `test_detection`, `test_misidentification`, `test_assignments`, `test_dates`, `test_proxy_scan`, `test_reorg_safety`, `test_safety`, `test_longtail`, `test_iphone`, `test_canon_cinema`, `test_in_camera_proxies`, `test_output_profiles`, `test_resume_verify`, `test_engine_v2`, `test_detectors_and_reorg_v2`. The audit findings, implementation plan, and coverage map live in `docs/audit/` (`AUDIT-FINDINGS.md`, `IMPLEMENTATION-PLAN.md`).

## Distribution & Sparkle Auto-Updates

- **Sparkle 2** (`2.10+` via SPM in `ProxyTranscoder/project.yml`) wrapped by `Services/UpdaterController.swift`:
  - `Proxy Transcoder ▸ Check for Updates…` menu item + `Updates` section in Settings (auto-check, auto-download, last checked, version/build)
  - Pauses background update checks during active renders/reorganizations (`SPUUpdaterDelegate`), stops the Python bridge before relaunch, and stays disabled in `--snapshot-dir` mode
  - `SUFeedURL`: `https://raw.githubusercontent.com/joshrogers117/resolve-proxy-transcoder-app/main/appcast.xml`
  - `SUPublicEDKey` in `Info.plist`; EdDSA private key lives in the macOS login Keychain under account `com.emotionstudios.ProxyTranscoder` (never committed)
- **Signing & Hardened Runtime**:
  - Debug uses `Apple Development` (Automatic); Release uses `Developer ID Application` (Manual, `ENABLE_HARDENED_RUNTIME=YES`, `CODE_SIGN_INJECT_BASE_ENTITLEMENTS=NO`, `--timestamp`)
  - `PythonBridge` runs Python with `-B` and `PYTHONDONTWRITEBYTECODE=1`, and a build phase strips `__pycache__`/`.pyc` so the signed `.app` bundle is never mutated at runtime
- **Release script** (`scripts/release.sh` + `scripts/update_appcast.py`):
  - `./scripts/release.sh --local [--install]` — Release archive signed with `Apple Development` (no notarization) for local testing
  - `./scripts/release.sh [--version X.Y.Z --build N] [--publish]` — Developer ID sign (including Sparkle nested XPC/Autoupdate/Updater.app inside-out) → Apple notarization & stapling → notarized `.dmg` + EdDSA-signed `.zip` → updates `appcast.xml` → optionally publishes GitHub Release via `gh`
