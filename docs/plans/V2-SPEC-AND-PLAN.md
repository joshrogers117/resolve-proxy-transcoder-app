# Proxy Transcoder v2 — Specification & Implementation Plan

> Branch: `v2-engine-and-ui-overhaul`  
> Baseline commit: `fa2ffe6` (280 unit tests passing, Xcode Debug build green)

---

## 1. Product Vision & Goals

Proxy Transcoder is a native macOS SwiftUI app backed by DaVinci Resolve Studio's Python scripting API.

1. **Primary mission — Effortless, spec-accurate proxy/dailies transcoding via Resolve:**
   Point the app at any folder of camera media, pick (or customize) an output profile, and have Resolve build timelines at exact clip specs, render proxies with strict **codec, container, raster size, audio channel mapping, and file naming** compliance, and place them cleanly either beside the camera originals or in a chosen output root.
2. **Bonus mission — Intelligent camera identification & sloppy-media reorganization:**
   Inspect poorly organized offload drives, reliably identify cameras/recorders and shoot dates, let the user override anything cleanly, and atomically reorganize footage into a clean, navigable folder structure with full crash-safe undo.

All changes preserve the **Fail-Safe Design Principle** (never guess and move uncertain media; never clobber existing files; every move is atomic and reversible).

---

## 2. Phase 1 — Core Engine Spec Upgrades (Resolve Output, Audio, Naming, Raster, Verification)

### 2.1 Extended `OutputProfile` Schema (`output_profiles.py`)

Preserve 100% backward compatibility with existing saved `output_profiles.json` files (missing new keys default cleanly).

New/updated fields on `OutputProfile`:

| Field | Type | Default | Allowed Values / Rules |
|---|---|---|---|
| `resolution` | `str` | `"source"` | `"source"`, `"half"`, `"quarter"`, `"fit_1080p"` (max 1920×1080), `"fit_720p"` (max 1280×720), `"custom"` |
| `max_width` | `int` | `0` | Used when `resolution == "custom"`. `0` or `64..8192` (even). Aspect ratio always preserved (fit within `max_width × max_height`, never upscale above source). |
| `max_height` | `int` | `0` | Used when `resolution == "custom"`. `0` or `64..8192` (even). At least one of `max_width`/`max_height` must be > 0 when `resolution == "custom"`. |
| `audio_codec` | `str` | `"auto"` | `"auto"`, `"aac"`, `"lpcm"` (unchanged) |
| `audio_channel_mode` | `str` | `"same_as_source"` | `"same_as_source"` (leave clip track mapping intact), `"mono_tracks"` (map every embedded channel 1..N to its own discrete Mono track — Premiere-safe), `"stereo"` (single stereo track ch 1-2), `"none"` (`ExportAudio = False`) |
| `audio_bit_depth` | `int` | `0` | `0` (Resolve default), `16`, `24`. Ignored for AAC; applied for PCM/LPCM. |
| `audio_sample_rate` | `int` | `0` | `0` (Resolve default), `44100`, `48000` |
| `filename_prefix` | `str` | `""` | Sanitized `[A-Za-z0-9._-]{0,32}` (no path separators, no `..`). |
| `filename_suffix` | `str` | `""` | Sanitized `[A-Za-z0-9._-]{0,32}` (e.g., `"_Proxy"`). |
| `data_burn_in` | `str` | `""` | `""` (default / off), `"None"`, `"Same as project"` |
| `color_space_tag` | `str` | `""` | `""` (default / Resolve project), or valid Resolve tag token (e.g., `"Same as Project"`, `"Rec.709"`, `"Rec.709-A"`) |
| `gamma_tag` | `str` | `""` | `""` (default), or valid Resolve gamma tag token (e.g., `"Same as Project"`, `"Rec.709-A"`, `"Gamma 2.4"`) |

#### Raster Sizing Rules (`output_dimensions(profile, width, height)`)
- `"source"` → `(w, h)`
- `"half"` / `"quarter"` → divide by 2 or 4, round to nearest even `>= 2` (existing behavior).
- `"fit_1080p"` → fit within `(1920, 1080)` preserving aspect ratio, never upscale if source is already smaller, even dimensions `>= 2`.
- `"fit_720p"` → fit within `(1280, 720)` preserving aspect ratio, never upscale, even dimensions `>= 2`.
- `"custom"` → fit within `(max_width or inf, max_height or inf)` preserving aspect ratio, never upscale, even dimensions `>= 2`.
- Helper `preview_dimensions(profile, sample_w=4096, sample_h=2160)` for UI preview.

#### Built-in Profiles
Keep the 4 existing built-in IDs untouched (`builtin.h264-auto`, `builtin.h265-auto`, `builtin.prores-proxy`, `builtin.prores-lt`) so existing tests and defaults remain valid, and add two practical production defaults:
- `builtin.prores-proxy-1080p`: `"ProRes 422 Proxy (1080p)"` — QuickTime, `ProRes422P`, `fit_1080p`, PCM 24-bit / 48 kHz, `same_as_source`, suffix `"_Proxy"`
- `builtin.h264-1080p-proxy`: `"H.264 1080p (_Proxy)"` — QuickTime, `H264`, auto bitrate, `fit_1080p`, AAC, `same_as_source`, suffix `"_Proxy"`

Update `describe(profile)` to succinctly include raster, audio channel/depth (when non-default), and naming suffix/prefix (when set).

#### File Naming Strategy (Deterministic in Individual Clips Mode)
DaVinci Resolve's `SetRenderSettings` in Individual Clips mode (`SetCurrentRenderMode(0)`) does **not** expose `FileNamePrefix`/`FileNameSuffix` keys (`CustomName` overwrites every clip to one name). Therefore:
1. Add `expected_proxy_stem(profile, source_stem) -> str` returning `f"{profile.filename_prefix}{source_stem}{profile.filename_suffix}"`.
2. During Resolve rendering:
   - Resolve renders individual clips using source names (`UseUniqueFilenames = False`).
   - If `profile.filename_prefix` or `profile.filename_suffix` is non-empty, render into a staging subfolder `.ptx_staging_{timeline}` inside `proxy_dir` (or safely rename verified outputs) and atomically `os.replace()` each verified `{stem}{ext}` to `{prefix}{stem}{suffix}{ext}` in `proxy_dir`, cleaning up the staging dir once empty.
   - Using a per-job staging subdir inside `proxy_dir` guarantees: (a) same filesystem for atomic `os.replace`, (b) never overwrites an existing un-suffixed file, and (c) cleanly separates newly rendered files from previously completed proxies on resume!
3. `_acceptable_proxy_stems(clip, profile=None)`:
   - Always accepts the base clip stem(s) AND, when `profile` has prefix/suffix, specifically matches `expected_proxy_stem(profile, base_stem)` for profile-aware detection/verification (while keeping backward compatibility when `profile=None`).
   - Update `_detect_existing_proxies()`, `remove_unusable_proxies()`, `prepare_render()`, and `_post_render_cleanup()` to thread `profile` cleanly.

### 2.2 Resolve Timeline & Audio Mapping Fixes (`resolve_proxy_transcode.py`, `output_profiles.py`)

1. **Fix Timeline FPS Locking Order (`render_proxies`):**
   - Format FPS cleanly for Resolve (`_format_resolve_fps(fps)`: e.g., `23.976` → `"23.976"`, `29.97` → `"29.97"`, `59.94` → `"59.94"`, `24.0` → `"24"`, `25.0` → `"25"`, `30.0` → `"30"`, `50.0` → `"50"`, `60.0` → `"60"`).
   - Call `project.SetSetting("timelineFrameRate", fps_str)`, `project.SetSetting("timelineResolutionWidth", str(spec.width))`, and `project.SetSetting("timelineResolutionHeight", str(spec.height))` **before** calling `pool.CreateTimelineFromClips(tl_name, imported)`.
   - Continue setting timeline-level `useCustomSettings` + resolution + fps after creation as defense-in-depth, and log a clear warning if Resolve rejects the frame rate.
2. **Apply Explicit Audio Channel Mapping (`apply_audio_mapping`):**
   - When `profile.audio_channel_mode == "mono_tracks"`: for each imported `MediaPoolItem`, read `GetAudioMapping()` (JSON) to discover `embedded_audio_channels` (fallback to `spec.audio_channels`). If > 0, call `mp_item.SetAudioMapping(json.dumps({"track_mapping": {"1": {"channel_idx": [1], "mute": False, "type": "mono"}, ...}}))` **before** creating the timeline so every source channel becomes its own discrete mono track.
   - When `profile.audio_channel_mode == "stereo"`: map channels 1..2 (or `[1, 1]` for mono source) to a single `"stereo"` track via `SetAudioMapping()`.
   - When `profile.audio_channel_mode == "none"`: set `ExportAudio = False` in `SetRenderSettings` (and skip audio codec/bit-depth/sample-rate calls).
   - When `profile.audio_channel_mode == "same_as_source"`: leave `MediaPoolItem` audio mapping untouched (default).
   - Apply `AudioBitDepth` (when `audio_bit_depth > 0` and codec is PCM/LPCM), `AudioSampleRate` (when `audio_sample_rate > 0`), `DataBurnIn` (when non-empty), `ColorSpaceTag` (when non-empty), and `GammaTag` (when non-empty) as individual `SetRenderSettings()` calls with non-fatal warnings if Resolve refuses any key.
3. **Resilient Render Preset Selection:**
   - Look for exact `"Premiere XML"` first, then case-insensitive substring `"premiere xml"`, then `"premiere"`. If none found, log a warning rather than silently assuming it loaded.
4. **Resolve Project Hygiene:**
   - Support optional `project_mode` (`"reuse"` vs `"new"`, default `"new"` for safety or `"reuse"` when opted in; plus clean handling if user wants to keep Resolve project list tidy).
   - Restore the user's previously open Resolve project after `read_clip_properties()` deletes its temporary `_proxy_scan_*` project (`pm.LoadProject(prev_name)` when `prev_name` existed!).

### 2.3 Container & Audio Verification (`proxy_verify.py`)

- Extend `ProxyProbe` with `audio_tracks: Optional[int] = None` and `audio_channels: Optional[int] = None`.
- In `_probe_quicktime()`, also inspect `soun` tracks (`hdlr == b"soun"`), parsing `mdia/minf/stbl/stsd` audio sample entry channel count (bytes 24..26 of QuickTime sound sample description v0/v1/v2, or `chan` / `esds` fallback) to report `audio_tracks` and total `audio_channels`.
- In `_post_render_cleanup()`, if `ExportAudio` was enabled and the source clip had `audio_channels > 0` and `probe.audio_tracks == 0`, flag a warning on `RenderResult.warnings` so silent audio drops never go unnoticed.

### 2.4 Clean Debug Logging (`bridge.py`)

- Move bridge debug log from `~/Desktop/proxy-transcoder-debug.log` to `~/Library/Logs/ProxyTranscoder/bridge.log` (creating directory if needed, non-fatal if unwritable).
- Expose `get_log_path` RPC or return `log_path` in `ping` / `bridge_info` so the Swift app can offer **"Open Bridge Log"** in the Help/File menu.

---

## 3. Phase 2 — Camera Detection, Local Media Probing, Fast Preflight, & Reorg Engine

### 3.1 Broadened Camera Detection + Catch-All Unidentified Video (`detectors.py`, `resolve_proxy_transcode.py`)

1. **New brand detectors in `detectors.py`:**
   - **`DJIDetector`**: QuickTime `moov/meta` or `moov/udta` atoms containing DJI markers (`DJI`, `dji.camera`, `Ronin 4D`, `Inspire`, `Mavic`, `Air 3`, `Mini 4 Pro`, `Osmo Pocket`, `Osmo Action`), plus `DJI_####` / `DJI_YYYYMMDDHHMMSS_####_D` naming patterns when paired with `.mov`/`.mp4` + optional `.srt` telemetry sidecar.
   - **`PanasonicDetector`**: Path structure `/PRIVATE/AVCHD/` or `/CONTENTS/VIDEO/` (P2) or QuickTime/MP4 header/meta markers (`Panasonic`, `PANA`, `LUMIX`, `DC-S5`, `DC-GH6`, `DC-GH7`, `AU-EVA1`, `Varicam`, `BS1H`, `S1H`, `S5IIX`).
   - **`GoProDetector`**: QuickTime `udta`/`meta` `GoPro`/`HERO` tags + `GX`/`GH`/`GP`/`GOPR` filename patterns (paired with GoPro header confirmation so plain files aren't misclaimed; skips `.LRV` low-res GoPro proxies in `in_camera_proxy_reason`!).
   - **`NikonDetector`**: `.nev` (N-RAW, definitive) + QuickTime/MP4 `NIKON` tags (`Z9`, `Z8`, `Z6III`, `ZR`).
   - **`AtomosDetector`**: QuickTime `meta`/`udta` `Atomos` / `Ninja` / `Shogun` tags for external ProRes/DNx recorders.
   - Add `.nev` to `VIDEO_EXTENSIONS`, and skip GoPro `.lrv` / DJI `.lrf` in-camera low-res proxies in `in_camera_proxy_reason()`.
2. **Catch-all Unidentified Video (`scan_input_folder`):**
   - When `_classify_media_file()` returns `None` for a video file in `VIDEO_EXTENSIONS` (and it's not an in-camera proxy), do **NOT** silently drop it!
   - Emit a fallback `CameraDetectionResult(camera_type="Unknown", camera_label="Unidentified", confidence="unresolved", evidence=[...], media_kind="video")`.
   - `_evaluate_card_review()` automatically marks these cards `needs_review=True` (`review_reason="unidentified-camera"`), so:
     - **Proxy transcoding works out-of-the-box** on ANY folder of video files (proxies go to `{Folder}_Proxy` or `{CustomRoot}/{Folder}_Proxy`).
     - **Reorganization safely refuses to auto-move** unidentified cards until the user assigns a camera name.
3. **Close remaining 3 audit residuals (`docs/audit/COVERAGE.md`):**
   - **#57**: Sony stripped-path fallback checks `MEDIAPRO.XML` / header even when `/M4ROOT/CLIP/` or `/XDROOT/Clip/` marker was stripped.
   - **#38**: `_find_photo_folders()` excludes any folder that is an ancestor OR descendant of a detected video card folder (`_is_same_or_nested`), so loose stills inside a video card never create an overlapping move that fails with ENOENT.
   - **#30**: MP3 audio companion stem-overlap matching checks within ±1 calendar day (not only exact same date) to tolerate midnight clock drift between WAV and MP3 cards.

### 3.2 Pure-Python Local Media Metadata Probing (`media_probe.py`)

Create `ProxyTranscoder/Resources/PythonBridge/media_probe.py` (stdlib-only, zero external dependencies):
- Fast atom-based QuickTime/MP4 metadata probe (`probe_media_metadata(path) -> MediaMetadata`) reading:
  - `width`, `height` (from video `tkhd` / `stsd`)
  - `duration_sec` (from video `mdhd`)
  - `fps` (from video `stts` sample count / duration or `mdhd` timescale / sample delta)
  - `codec` (FourCC from video `stsd` mapped to readable names: `avc1`→H.264, `hvc1`/`hev1`→H.265, `apch`→ProRes 422 HQ, `apcn`→ProRes 422, `apcs`→ProRes 422 LT, `apco`→ProRes 422 Proxy, `ap4h`→ProRes 4444, `ap4x`→ProRes 4444 XQ, `AVdn`→DNxHD/HR)
  - `audio_channels` (sum of `soun` track channel counts from `stsd`)
- Run during `scan_input_folder()` for `.mov`/`.mp4` files (capped/fast — only seeks header atoms, never reads `mdat`), so `ScanResultsView` immediately displays resolution, fps, audio channels, and codec before Resolve is even touched!
- During `preflight`, Resolve `read_clip_properties()` still enriches RAW/MXF clips (`.r3d`, `.braw`, `.crm`, `.mxf`, `.ari`, `.nev`) and camera metadata, and **caches** Resolve properties per `(path, mtime, size)` in bridge `_state` so repeated preflights never re-import unchanged clips!

### 3.3 Fast Destination Refresh & Card Selection (`bridge.py`, `resolve_proxy_transcode.py`)

1. **`refresh_destination` RPC method (`bridge.py`):**
   - Takes `output_mode`, `output_base`, `output_path`, `output_profile`, optional `selected_sources`, optional `force_rerender`.
   - Recomputes `_assign_proxy_dirs`, `_detect_existing_proxies`, `disk_space_available_gb`, `estimated_size_gb`, `space_error`, `profile_check`, `clips_to_render`, `clips_proxied`, `skipped_cards`, and updated `cards` **purely locally — NO temp Resolve project, NO media re-import**.
2. **Per-Card Selection (`selected_sources`) & Force Re-render (`force_rerender`):**
   - Both `preflight`, `refresh_destination`, and `render` accept optional `selected_sources: [str]` (list of card `source` paths; `None`/omitted = all cards) and `force_rerender: bool = False`.
   - When `force_rerender=True`, `prepare_render` includes all clips of selected cards (even `proxy_state == "ok"`), safely replacing existing proxies on completion.
3. **Flexible Reorganization (`build_reorganize_plan`):**
   - **Folder layout templates (`folder_template`):**
     - `"standard"` (default): `{job}/{date}/{media}/{camera}/{card}`
     - `"date_only"`: `{date}/{media}/{camera}/{card}` (no job wrapper)
     - `"camera_first"`: `{job}/{camera}/{date}/{card}`
   - **Per-card date & camera overrides:** `assignments` entries now support optional `"date": "YYYYMMDD"` (validated via `_parse_valid_date`) in addition to `"camera_label"` and `"confirm"`, and work on **any** card (not just `needs_review` cards) so users can override a misdetected camera or mis-clocked date cleanly.

---

## 4. Phase 3 — Verification & Iteration on Python Engine

- Maintain 100% pass rate on all 280 existing tests.
- Add comprehensive new unit test suites:
  - `tests/test_engine_v2.py`:
    - Extended `OutputProfile` validation, serialization, backward compatibility with v1 JSON files, `fit_1080p` / `fit_720p` / `custom` raster math (no upscaling, aspect preserved, even dims).
    - Audio mapping (`mono_tracks`, `stereo`, `none`, `same_as_source`), `AudioBitDepth`, `AudioSampleRate`, `DataBurnIn`, `ColorSpaceTag`, `GammaTag` applied via fake Resolve project + refusal warnings.
    - Timeline FPS set on project BEFORE `CreateTimelineFromClips`.
    - File naming prefix/suffix staging + atomic rename + resume detection + post-render verification.
    - QuickTime audio track & channel probing in `proxy_verify.py` and `media_probe.py`.
    - `refresh_destination` fast path (asserts `read_clip_properties` / Resolve import is NOT called), `selected_sources`, `force_rerender`.
    - Bridge log path moved off Desktop.
  - `tests/test_detectors_and_reorg_v2.py`:
    - New DJI, Panasonic, GoPro (including `.LRV` proxy skip), Nikon (`.nev`), Atomos detectors.
    - Catch-all Unidentified video card (present in scan, flagged `needs_review`, excluded from reorg auto-move, still transcodeable).
    - Audit residuals #57 (stripped Sony XDROOT + MEDIAPRO.XML), #38 (loose stills nested inside video card), #30 (MP3 companion across ±1 day).
    - Reorg folder templates (`standard`, `date_only`, `camera_first`) + per-card camera & date overrides on normal cards.
- Review and iterate on any failures, edge cases, or subtle regressions before touching Swift UI.

---

## 5. Phase 4 — Front-End SwiftUI UI/UX Overhaul

Design principle: **Simple and calm by default, full pro control one click away.** Native macOS HIG feel using the existing `DesignSystem` tokens (`Spacing`, `Radius`, `CardStyle`, `SectionCard`, `Chip`, `StatCard`).

### 5.1 Models & Bridge Integration (`OutputProfile.swift`, `AppState.swift`)
- Mirror all new `OutputProfile` fields (`maxWidth`, `maxHeight`, `audioChannelMode`, `audioBitDepth`, `audioSampleRate`, `filenamePrefix`, `filenameSuffix`, `dataBurnIn`, `colorSpaceTag`, `gammaTag`) with resilient decoding defaults.
- Add `selectedCardSources: Set<String>` (defaults to all scanned cards), `forceRerender: Bool = false`, `reorgFolderTemplate: String = "standard"`, `reorgDateOverrides: [String: String] = [:]`.
- Wire `scheduleDestinationPreflightRefresh()` to call the fast **`refresh_destination`** RPC instead of full `preflight` (eliminates the Resolve freeze when toggling destination or card selection or force-rerender!).
- Add **"Open Bridge Log…"** menu command in `ProxyTranscoderApp.swift`.

### 5.2 Scan Results (`ScanResultsView.swift`)
- Per-card inclusion checkbox in the sidebar + "Select All / None" quick toggle in the footer, showing `X of Y cards selected (N clips)`.
- Display live probed clip metadata (Resolution, FPS, Audio channels, Codec) immediately after scan — no longer all `—` until preflight!
- Clear visual treatment for `Unidentified` camera cards with an inline "Label Camera…" popover right in the card detail header so users can name unknown folders immediately (or just leave them and hit Run Preflight to transcode right away).
- Make the workflow clear: primary CTA **"Continue to Render Setup"** (or **"Run Preflight"**), secondary **"Reorganize Footage"** button.

### 5.3 Preflight / Render Setup (`PreflightView.swift`)
- **At-a-glance Spec Summary Strip** inside the Render Settings card: compact chips showing `Container`, `Codec`, `Raster`, `Audio` (codec + channel layout + depth/rate), and `Naming` (e.g. `*_Proxy.mov`), plus profile picker & **"Customize…"** button.
- **Fast Destination Toggle** (*Next to source* / *Custom folder*) using `refresh_destination` (instant update, no Resolve reload).
- **Resume / Re-render Control**: clear display of `"X to render · Y already proxied"` plus an optional **"Re-render already proxied clips"** toggle when proxied clips exist.
- Show exact preview of target proxy output folders per selected card (expandable disclosure) so the user knows *before* clicking Start Render exactly where files will land.

### 5.4 Output Profile Editor (`OutputProfilesEditor.swift`)
Clean grouped macOS Form with progressive disclosure:
- **Format**: Container + Codec (live from Resolve, with graceful offline fallback).
- **Raster Size**: Segmented/dropdown picker (`Same as source`, `Half`, `Quarter`, `Fit 1080p`, `Fit 720p`, `Custom`), custom Max Width × Max Height fields when Custom is selected, plus a live calculated preview (e.g. `4096×2160 → 1920×1012`).
- **Bitrate & Encoding**: Only shown for codecs that take bitrate (Long-GOP), cleanly hidden/explained for ProRes/DNx.
- **Audio**:
  - Codec (`Automatic`, `AAC`, `PCM`)
  - Channel Mapping (`Same as source`, `Discrete Mono Tracks`, `Stereo Mixdown`, `No Audio`) with brief helper caption explaining Premiere proxy compatibility
  - Bit Depth (`Auto`, `16-bit`, `24-bit` — shown when PCM) & Sample Rate (`Auto`, `48 kHz`, `44.1 kHz`)
- **File Naming**: Prefix & Suffix text fields (with quick chip buttons like `+ _Proxy`) + live example preview (`A001C001.MXF → A001C001_Proxy.mov`).
- **Advanced / Dailies (DisclosureGroup, collapsed by default)**: Data Burn-In, Color Space Tag, Gamma Tag.

### 5.5 Reorganize View (`ReorganizeView.swift`, `ReviewAssignmentView.swift`)
- Fix stale `ConflictsCard` copy so blocked collisions vs auto-suffixed report collisions are accurately described.
- Add **Folder Layout** template picker (`Job / Date / Media / Camera`, `Date / Media / Camera`, `Job / Camera / Date`) right beside Job Name.
- Allow clicking an edit icon on **any** card/reel in the Preview tree to override its camera model label or shoot date (`YYYYMMDD`), immediately rebuilding the preview.
- On `ReorganizeCompleteView`, make **"Continue to Proxy Transcode"** automatically re-scan the organized root folder and carry the user seamlessly into Scan Results.

---

## 6. Phase 5 — Final Verification

1. `python3 -m unittest discover -s tests` — all tests pass (280+ existing + all new v2 tests).
2. `cd ProxyTranscoder && xcodegen generate && xcodebuild -scheme ProxyTranscoder -configuration Debug build` — builds cleanly with zero errors and minimal/zero warnings.
3. End-to-end JSON-RPC bridge smoke tests via CLI (`scan`, `output_profiles`, `save_output_profiles`, `refresh_destination`, `reorganize_plan`, `reorganize_execute`, `reorganize_undo`) on synthetic multi-camera + sloppy-offload fixtures.
4. Code review of full git diff against this spec before handing back to the user for real-world external-drive testing with DaVinci Resolve.
