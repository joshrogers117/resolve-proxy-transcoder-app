# Closing Coverage Audit — 6-Phase Hardening

Final completeness critic pass over all 78 confirmed findings in `AUDIT-FINDINGS.md`.
Every status below is grounded in current committed code that was read directly, plus the
guarding test(s) where one exists. Line numbers are CURRENT (the audit doc's numbers are
stale — the files were refactored and have grown).

## Gate results

- **Test suite:** `python3 -m unittest discover -s tests` → **148 tests, OK (all pass)**, 0 failures / 0 errors.
- **Swift build:** `cd ProxyTranscoder && xcodegen generate && xcodebuild -scheme ProxyTranscoder -configuration Debug build` → **BUILD SUCCEEDED** (exit 0).

## Status tally (78 findings, #0..#77)

| Status | Count | Findings |
|---|---|---|
| CLOSED | 69 | all except those listed below |
| PARTIAL | 7 | #30, #33, #38, #40, #59, #71, #74 |
| DEFERRED | 1 | #66 (by-design; data-loss consequence refuted) |
| NOT-ADDRESSED | 1 | #57 (LOW under-detection, non-destructive) |

No data-loss or misidentification finding is PARTIAL/NOT-ADDRESSED in a way that risks
irreversible media loss. Every PARTIAL/DEFERRED/NOT-ADDRESSED item is LOW or MEDIUM and
non-destructive. See Blockers (none) and Residuals.

## Coverage matrix

DL = [DATA-LOSS] flagged. Severity from AUDIT-FINDINGS.md.

| # | Sev | DL | Status | Fix location | Guarding test(s) |
|---|---|---|---|---|---|
| 0 | CRITICAL | DL | CLOSED | detectors.py `_apply_resolve_model_evidence` (90-150) + `_label_is_at_least_as_specific` (212-244); RED/BMD `add_resolve_evidence` delegate | test_misidentification `test_h_red_resolve_does_not_downgrade_specific_label` |
| 1 | HIGH | DL | CLOSED | resolve_proxy_transcode.py `_evaluate_card_review` (691-762); gate enforced build_reorganize_plan (2374-2380) | test_safety `NeedsReviewGateTests` (6) |
| 2 | HIGH | DL | CLOSED | detectors.py `ARRIDetector.collect_evidence` (1358-1474) — bare ALE ≤ inferred | test_misidentification `test_e_*`, `test_e_stray_ale_arri_evidence_only_inferred_and_loses` |
| 3 | HIGH | DL | CLOSED | detectors.py ARRI .mov header fallback (1382-1474); never returns None | `test_c_arri_mov_header_resolves_model_strong`, `test_d_arri_mov_no_signal_is_never_dropped`, `test_d_..._survives_scan_and_is_gated` |
| 4 | HIGH | DL | CLOSED | detectors.py `_detect_model_from_ale`/`_parse_ale_clip_models` (1587-1726) per-clip row match | `test_f_each_clip_resolves_to_its_own_ale_row` |
| 5 | HIGH | DL | CLOSED | detectors.py ARRI requires positive signal for >inferred (1410-1473); header anchor gate | `test_hole1_bare_alexa_token_no_anchor_is_not_confident_arri`, `test_b_stripped_canon_no_header_*` |
| 6 | HIGH | DL | CLOSED | detectors.py `_detect_model_from_crm` anchored regex (835) + `_normalize_canon_model` (844-884) | `test_i_crm_model_followed_by_junk_is_clean_or_generic`, `test_i_crm_runon_header_does_not_leak_into_label` |
| 7 | HIGH | DL | CLOSED | resolve_proxy_transcode.py `sanitize_label` (143-189) applied at all path sites (2470/2671/2726) | test_safety `SanitizeLabelTests` (9) |
| 8 | HIGH | DL | CLOSED | detectors.py stripped-drive `_probe_canon_mxf_header` (983-1028) emits strong Canon | `test_a_stripped_canon_with_header_classifies_canon`, `..._routed_not_gated` |
| 9 | HIGH | DL | CLOSED | detectors.py `_sorted_model_map` longest-first (247-251) in shared resolve-evidence path | `test_g_sony_resolve_longest_first_fx30_not_fx3` |
| 10 | HIGH | DL | CLOSED | resolve_proxy_transcode.py `_detect_recorder_model` own+child only (1602-1702) | test_reorg_safety `RecorderScopeTests` (2) |
| 11 | HIGH | DL | CLOSED | resolve_proxy_transcode.py audio walk-up `_check_subtree_purity` + final gate (1776/1799-1813) | test_reorg_safety `AudioWalkUpEngulfTests`, `SubtreePurityHiddenVideoTests` |
| 12 | HIGH | DL | CLOSED | resolve_proxy_transcode.py `_find_photo_folders` DCIM-scoped + purity (1907-2054) | test_reorg_safety `PhotoCardRootScopeTests`, `SubtreePurityHiddenVideoTests` |
| 13 | HIGH | | CLOSED | resolve_proxy_transcode.py MP3 stem-overlap scoring (2602-2658) | test_reorg_safety `Mp3CompanionAttributionTests` (2) |
| 14 | HIGH | DL | CLOSED | resolve_proxy_transcode.py `_is_photo_file`/`_DCIM_ONLY_PHOTO_EXT` (1886-1904); DNG seq surfaced (2287-2290) | test_reorg_safety `DngSequenceTests`, `BareDngSequenceSurfacedTests` |
| 15 | HIGH | DL | CLOSED | resolve_proxy_transcode.py `_find_unclassified_media_folders` (2229-2303) → blocked/excluded | test_reorg_safety `UnclassifiedMediaTests` |
| 16 | HIGH | DL | CLOSED | detectors.py `_is_junk_camera_string` (195-209) rejects unit letters; engine backstop (732-737) | test_misidentification `UnitLetterRejectionGuardTests` (5), test_safety `test_unit_letter_label_card_is_gated` |
| 17 | HIGH | DL | CLOSED (test gap) | bridge.py handle_preflight mixed-model refresh (341-356) no longer trusts clips[0]; engine `_evaluate_card_review` mixed-model (742-754) | test_safety `NeedsReviewGateTests` (engine side; bridge path needs live Resolve) |
| 18 | HIGH | DL | CLOSED | resolve_proxy_transcode.py `_DATE_COMPACT` boundary-anchored (1087) + `_parse_valid_date` (1465-1484) | test_dates `SBoundary_LongDigitRunNotADate`, `S6_ResolutionNotADate`, `S3_AncestorNumberIgnored` |
| 19 | HIGH | DL | CLOSED | resolve_proxy_transcode.py `_collect_valid_clip_dates` (1515) + outlier removal (1543) + year window | test_dates `S7_InvalidTokenIgnored`, `S8_FutureDateRejected`, `S2_OutlierDropped` |
| 20 | HIGH | DL | CLOSED | resolve_proxy_transcode.py `_dest_key` normcase+casefold (2748-2753) | test_safety `test_case_only_destination_difference_is_detected` |
| 21 | HIGH | DL | CLOSED | resolve_proxy_transcode.py execute_reorganize pending-before-move + per-move status (2954-3044); log v2 | test_safety `TransactionalLogTests` (log_exists/version_2/per_move/terminal/valid_json) |
| 22 | HIGH | DL | CLOSED | bridge.py non-daemon reorg thread + cancel + SIGTERM/atexit join (858-865, 701-702, 762-812) | test_safety `BridgeTeardownTests` (3) |
| 23 | HIGH | DL | CLOSED | resolve_proxy_transcode.py duplicate_card HARD-STOP (2788-2816) | test_safety `test_duplicate_card_is_not_silently_auto_suffixed` |
| 24 | HIGH | | CLOSED | resolve_proxy_transcode.py `derive_proxy_dir` + per-card subfolder (3885-3914); cleanup card-scoped (1007-1027) | test_proxy_scan `PerCardProxyScopingTests`, `CleanupScopingTests`, `CustomRootProxyScopingTests`, `CaseInsensitiveProxyScopingTests` |
| 25 | MEDIUM | DL | CLOSED (via gate) | resolve_proxy_transcode.py `_evaluate_card_review` blocks <strong (720-726) | test_safety `NeedsReviewGateTests` |
| 26 | MEDIUM | | CLOSED | detectors.py RED `_model_family` family-base compare (448-463) | test_detection `test_red_kmdbk_serial_resolves_komodo_6k`, `test_red_komodox_serial_resolves_komodo_x` |
| 27 | MEDIUM | | CLOSED | detectors.py MXF header separator-normalize (962) + resolve path (114-117) | test_detection `test_canon_r5c_double_space_header`, `test_canon_r5c_hyphen_header`, `test_canon_plain_r5_header_stays_r5` |
| 28 | MEDIUM | DL | CLOSED | detectors.py `_detect_model_from_clip_xml` requires NonRealTimeMeta root + manufacturer=sony (1270-1289) | test_misidentification `test_j_foreign_m01_xml_not_claimed_sony`, `test_j_real_sony_nrt_xml_resolves_model` |
| 29 | MEDIUM | | CLOSED | resolve_proxy_transcode.py generic-Sony in `GENERIC_ECOSYSTEM_LABELS`, gated (107-119, 730) | test_safety `test_generic_only_sony_card_is_gated_not_moved` |
| 30 | MEDIUM | | PARTIAL | resolve_proxy_transcode.py MP3 within-date stem scoring (2593-2658); ±1-day clock-drift across dates still drops to Unknown_Recorder | test_reorg_safety `Mp3CompanionAttributionTests` (within-date only) |
| 31 | MEDIUM | DL | CLOSED | resolve_proxy_transcode.py generic-ecosystem cards gated (2374-2380) | test_safety `test_generic_only_sony_card_is_gated_not_moved` |
| 32 | MEDIUM | DL | CLOSED | resolve_proxy_transcode.py `_parse_valid_date` datetime() + window (1465-1484) | test_dates `S7_InvalidTokenIgnored`, `S8_FutureDateRejected` |
| 33 | MEDIUM | DL | PARTIAL | resolve_proxy_transcode.py `_CLIP_DATE_PATTERN` still brand-agnostic but every match calendar-validated + outlier-filtered (1094, 1465, 1543) | test_dates `S7_InvalidTokenIgnored` |
| 34 | MEDIUM | DL | CLOSED | resolve_proxy_transcode.py mtime fallback uses min() across all clips (2450-2457) | test_dates `S5_EarliestMtime` |
| 35 | MEDIUM | DL | CLOSED (mitigated) | resolve_proxy_transcode.py same-date collisions now hard-stop, not silent suffix (2788-2816) | test_safety `CollisionSafetyTests` |
| 36 | MEDIUM | | CLOSED | resolve_proxy_transcode.py `_get_clean_card_name` gated by `_looks_like_camera_model` (2178-2187); identity net (2362-2411) | test_reorg_safety `RenameMergeGuardTests` (2) |
| 37 | MEDIUM | | CLOSED | resolve_proxy_transcode.py ancestor date validated; clip date preferred (2429-2443) | test_dates `S3_AncestorNumberIgnored`, `S1_PlainClipDate`, `S4_AncestorDateFallback` |
| 38 | MEDIUM | | PARTIAL | `_find_photo_folders` exclude is exact-string (2001/2032), no ancestor/descendant source-overlap guard; loose stills nested inside a video card still produce overlapping moves → failed (logged, recoverable) move | none (no nested-stills-in-video-card fixture) |
| 39 | MEDIUM | DL | CLOSED | resolve_proxy_transcode.py card date computed once, reused for video + _Reports move (2419-2536) | test_dates `S9_ReportSharesVideoDate` |
| 40 | MEDIUM | | PARTIAL | execute_reorganize cleanup walk (3058-3088) still traverses whole scan_root in anti-nesting case; deletes pre-existing EMPTY user dirs (recorded in cleaned_dirs, recreated on undo). os.rename atomicity makes FAILED-move-source deletion impossible (refuted half) | test_safety `test_undo_does_not_delete_preexisting_empty_user_dir` (undo-restore side) |
| 41 | MEDIUM | DL | CLOSED | resolve_proxy_transcode.py photo DCIM-scoping + purity (1907-2054) | test_reorg_safety `PhotoCardRootScopeTests`, `SubtreePurityHiddenVideoTests` |
| 42 | MEDIUM | | CLOSED | resolve_proxy_transcode.py MP3 stem-match (2624-2658) | test_reorg_safety `Mp3CompanionAttributionTests` (2) |
| 43 | MEDIUM | DL | CLOSED | resolve_proxy_transcode.py boundary-anchored `_DATE_COMPACT` + `_parse_valid_date` across video/audio/photo (1087/1465/1817/2044) | test_dates `SBoundary_LongDigitRunNotADate`, `S6`, `S3` |
| 44 | MEDIUM | | CLOSED | resolve_proxy_transcode.py undo_reorganize runs from in_progress/failed log; moving-record disk probe (3156-3247) | test_safety `test_undo_works_from_in_progress_log`, `test_undo_recovers_moving_record_found_at_dest`, `test_undo_moving_record_found_at_src_is_noop` |
| 45 | MEDIUM | | CLOSED | resolve_proxy_transcode.py `_write_log_durable` temp+fsync+os.replace+dir-fsync (2862-2880) | test_safety `test_atomic_write_uses_temp_then_replace` |
| 46 | MEDIUM | | CLOSED | resolve_proxy_transcode.py `_find_camera_type_folder` own-name `_Proxy` only (3722-3728) | test_proxy_scan `PerCardProxyScopingTests`, `DetectRenderParityTests` |
| 47 | MEDIUM | | CLOSED | resolve_proxy_transcode.py `os.walk(onerror=_on_walk_error)` (543) → preflight warnings (3426-3427) | test_proxy_scan `ScanOnErrorTests` (3) |
| 48 | MEDIUM | | CLOSED | resolve_proxy_transcode.py proxy size+mtime sanity (`_MIN_PROXY_BYTES`, usable check, 884/969-987) | test_proxy_scan `ProxyStatusSizeTests` (3), `ProxyMtimeProvenanceTests` (3) |
| 49 | MEDIUM | | CLOSED | resolve_proxy_transcode.py detection & render share `derive_proxy_dir` (945/3882/4101) | test_proxy_scan `DetectRenderParityTests` (2) |
| 50 | LOW | | CLOSED | detectors.py `_best_labeled` highest-confidence labeled evidence, stable tie (1907-1927) | indirect via DSMC3/serial tests |
| 51 | LOW | | CLOSED | detectors.py `_scan_model_in_regions` ascii+utf16 decode (661-676) | test_detection `test_braw_utf16_model_is_resolved` |
| 52 | LOW | | CLOSED | detectors.py separate head/tail regions + overlap (628-631) | test_detection `test_blackmagic_mov_marker_straddling_seam_is_detected`/`_resolves_model` |
| 53 | LOW | | CLOSED (optimized) | detectors.py `_head_has_bmd_signal` gates 4MB tail read (614-659) | indirect via seam tests |
| 54 | LOW | | CLOSED | detectors.py ALE cache stores `{}` not None, iterates all ALEs (1603-1702) | indirect via ALE per-clip tests |
| 55 | LOW | | CLOSED | detectors.py unmapped capture bounded + `_normalize_canon_model` (835/879-882) | test_detection `test_canon_r5c_double_space_header`, `test_canon_plain_r5_header_stays_r5` |
| 56 | LOW | | CLOSED | detectors.py `_detect_model_from_xml` namespace-agnostic `root.iter()` (902-908) | indirect via Sony NRT path |
| 57 | LOW | | **NOT-ADDRESSED** | detectors.py Sony `collect_evidence` stripped-XDROOT fallback (1148-1166) still only calls `_detect_model_from_clip_xml`, not mediapro/header — bare XDROOT `Clip/` w/ MEDIAPRO.XML yields no Sony evidence, file silently dropped from scan | none |
| 58 | LOW | DL | CLOSED | detectors.py Sony/Canon header caches store positive only (`if cached`), None no longer poisons folder (930-934/1203-1207) | indirect (read-verified) |
| 59 | LOW | | PARTIAL | detectors.py NRT XML now version-agnostic (1268-1289, CLOSED half); `_detect_model_from_mediapro` (1309-1312) still single hardcoded namespace (URI version-stable, low impact) | none |
| 60 | LOW | DL | CLOSED | resolve_proxy_transcode.py `sanitize_label` at all path sites (143-189; 2470/2671/2726) | test_safety `SanitizeLabelTests` |
| 61 | LOW | | CLOSED | detectors.py DSMC3 moved to MODEL_MAP end (325) + longest-first + family compare | test_detection `test_red_dsmc3_with_concrete_model_resolves_concrete`, `test_red_dsmc3_with_raven_resolves_raven` |
| 62 | LOW | | CLOSED | detectors.py CRM+XML route through `_normalize_canon_model` (844-884) longest-first/validated | indirect via R5C tests |
| 63 | LOW | DL | CLOSED | resolve_proxy_transcode.py `_collect_valid_clip_dates` calendar+window validate (1515) | test_dates `S8_FutureDateRejected`, `S7_InvalidTokenIgnored` |
| 64 | LOW | | CLOSED | resolve_proxy_transcode.py `_select_date_after_outlier_removal` median+drop before min (1543) | test_dates `S2_OutlierDropped` |
| 65 | LOW | | CLOSED | resolve_proxy_transcode.py `_get_clean_card_name` exact-or-model+separator only (2163-2169) | test_longtail `test_short_label_does_not_swallow_longer_folder`, `test_clip_named_folder_not_collapsed` |
| 66 | LOW | | DEFERRED (by-design) | execute_reorganize cleanup keeps `protect_reorg_tree` heuristic (3062-3088); dual live-rechecked guard (significant files + os.listdir) prevents media-bearing-dir deletion; only empty scaffolding can vanish (data-loss refuted) | test_safety `test_undo_does_not_delete_preexisting_empty_user_dir` |
| 67 | LOW | | CLOSED | resolve_proxy_transcode.py `_is_self_nested_move` block + execute re-check (2821-2839/2490-2508/2918-2923) | test_longtail `SelfNestedMoveTests.test_single_flat_card_yields_no_executable_moves` |
| 68 | LOW | | CLOSED (superseded) | resolve_proxy_transcode.py dangerous collisions hard-stop instead of suffix (2757-2816) | test_safety `CollisionSafetyTests` |
| 69 | LOW | | CLOSED | resolve_proxy_transcode.py conflicts block at plan-build (2788-2816), so execute never moves a collided card | test_safety `CollisionSafetyTests` |
| 70 | LOW | | CLOSED | resolve_proxy_transcode.py `_looks_like_camera_model` preserves A_MAIN etc.; collisions blocked (2178-2187/2788-2816) | test_reorg_safety `RenameMergeGuardTests` |
| 71 | LOW | | PARTIAL (perf) | resolve_proxy_transcode.py `_count_files_in_tree` per-plan memo cache (1420-1442); finder full-tree walks remain (modest, framing overstated) | none (perf) |
| 72 | LOW | | CLOSED | resolve_proxy_transcode.py per-move just-in-time makedirs, no up-front bulk (3023-3025) | indirect (read-verified) |
| 73 | LOW | | CLOSED | resolve_proxy_transcode.py undo refuses occupied source (3251-3267) | test_safety `test_undo_refuses_to_clobber_occupied_source` |
| 74 | LOW | | PARTIAL | bridge.py handle_reorganize_execute still rebuilds plan on job_name change (568) but returns `replan_required` if new conflicts/review (572-586); clean rebuild still differs only in root-folder name (bounded) | indirect (replan path) |
| 75 | LOW | | CLOSED | resolve_proxy_transcode.py os.path.exists re-check immediately before each os.rename (3026-3028) | test_safety `test_undo_refuses_to_clobber_occupied_source` (#75 ref) |
| 76 | LOW | | CLOSED | resolve_proxy_transcode.py card_id fallback alnum-strip [:32] not [:4] (604-613) | test_longtail `FallbackCardIdTests` (2) |
| 77 | LOW | | CLOSED | resolve_proxy_transcode.py `_acceptable_proxy_stems` accepts segment + first-segment stems (887-904) | test_proxy_scan `LooseRedProxyTests` (2) |

## Blockers

**None.**

The 1 critical (#0) and all 24 high findings are CLOSED with passing guarding tests. All 36
[DATA-LOSS]-flagged findings are CLOSED or carry only a recoverable residual:

- #0..#24 (the critical + every high) — CLOSED. #17 is CLOSED in code at both the engine and
  bridge layers; only the bridge-side refresh lacks a dedicated unit test (it requires a live
  Resolve), and the engine-side mixed-model gate IS tested. Not a blocker.
- Every PARTIAL/DEFERRED/NOT-ADDRESSED item is LOW or MEDIUM severity, non-destructive
  (under-detection / recoverable misroute via atomic os.rename + transactional undo log /
  cosmetic-empty-dir / perf), and none can irreversibly destroy original media.

## Cross-phase regression scan

No regressions found where a later phase re-opened an earlier fix. Specific interactions checked:

1. **Assignment flow (Phase 5) vs collision/identity hard-stop (Phase 3).** A user assignment
   that resolves a needs_review card is still subject to the duplicate-card / identity hard-stop:
   same-model assignment for two same-identity offloads stays blocked; `confirm:True` only
   overrides the identity block when on-disk destinations are genuinely distinct, and still
   blocks when they collide. Verified by `test_same_model_assignment_stays_blocked`,
   `test_different_model_assignment_routes_to_distinct_dests`,
   `test_confirm_overrides_identity_block_when_dests_distinct`,
   `test_confirm_still_blocks_when_dests_collide`. The assigned label also passes through
   `sanitize_label` (`test_traversal_label_is_sanitized`). No interaction bug.

2. **output_mode threading (custom-root) vs per-card proxy scoping (Phase 4).** Detection and
   render both derive the proxy directory from the single `derive_proxy_dir()` formula, so a
   custom-root output plus a card collision still yields matching detect/render dirs and distinct
   per-card subfolders. Verified by `DetectRenderParityTests.test_detect_folder_matches_render_dir_custom_root`
   and `..._with_collision`, plus `CustomRootProxyScopingTests`. No drift between phases.

3. **Date selection (Phase 2) vs reorg date consistency (Phase 3).** The card date is computed
   once and reused for both the video move and its `_Reports` sibling, so date hardening does
   not split a shoot day. Verified by `S9_ReportSharesVideoDate`.

4. **needs_review gate (Phase 0.3) consumed by both engine reorg (Phase 0/3) and Swift UI
   (Phase 5.1).** The gate is enforced at plan-build (`continue` past needs_review cards) AND
   hard-blocks the Swift Reorganize button (`canExecuteReorganize` requires
   `pendingReviewCount == 0`). Render is intentionally NOT gated (it never moves originals).
   No double-execution: `_streaming_active` set before spawning the reorg thread.

5. **Shared resolve-evidence refactor (Phase 1) across all detectors.** #0/#9/#16 were closed by
   a single shared `_apply_resolve_model_evidence` rather than five copies, reducing the surface
   for inconsistency. All five detectors delegate to it; no detector was left on the old path.

## v2 Phase 2 update (2026-12-02)

Residuals #57, #30 and #38 below are now CLOSED (tests in
`tests/test_detectors_and_reorg_v2.py`, `ResidualTests`):

- **#57** — the stripped-path Sony fallback also reads the MP4/MXF header for a
  Sony model string (when MEDIAPRO.XML is missing, or present without a
  systemKind). Only a positive model string counts.
- **#30** — MP3 companions also match recorders on the day before/after, by
  clip-stem overlap only, and are filed under the WAV card's date.
- **#38** — `_find_photo_folders` never plans a photo move that is the same as,
  inside, or around a video card folder (stills ride with the card; a wider
  photo root is scoped down to the photo folder or skipped).

The rows and notes below are kept as the original audit record.

## Residual known-limitations (by design / acceptable)

These are genuine residuals that remain after the 6 phases. None is a blocker; all are
non-destructive and recoverable.

1. **#57 (NOT-ADDRESSED, LOW):** A bare/stripped Sony XDROOT `Clip/` folder that has lost its
   path marker but retains `MEDIAPRO.XML` yields no Sony evidence — the file is silently dropped
   from the scan (under-detection). Non-destructive: media is left untouched in place, never
   moved. Recommend a follow-up to invoke `_detect_model_from_mediapro`/header in the Sony
   stripped-path fallback.

2. **#30 (PARTIAL, MEDIUM):** MP3-companion attribution is robust *within* a date (stem-overlap
   scoring) but a recorder clock-drift across midnight (e.g. 20260203 vs 20260204) still files
   the MP3 card under `Unknown_Recorder`. No data loss — it is conservatively labeled rather than
   misattributed.

3. **#38 (PARTIAL, MEDIUM):** Loose non-DCIM stills nested *inside* a detected video card produce
   an overlapping photo move whose source is a child of the video move; the video move runs first
   and drags the stills along, so the photo move then ENOENTs (logged error, run reports
   `success=False`). Recoverable (atomic os.rename + transactional log); no untested
   nested-stills-in-video-card fixture exists.

4. **#40 + #66 (PARTIAL/DEFERRED, MEDIUM/LOW):** In the anti-nesting case (`scan_path == root_path`)
   the cleanup walk traverses the whole scan root and can delete pre-existing *empty* user
   directories (e.g. `A002 (no footage shot)`). They are recorded in `cleaned_dirs` and recreated
   empty on undo. Media-bearing directories cannot be deleted (dual live `os.listdir` +
   significant-file guard). The audit's data-loss framing was refuted; intent-bearing empty
   scaffolding loss is reversible.

5. **#74 (PARTIAL, LOW):** `handle_reorganize_execute` still rebuilds the plan when the job name
   changes at execute time, guarded so any new conflict/review forces re-review (`replan_required`).
   A *clean* rebuild still executes under a different top-level job-folder name than previewed,
   but job_name only controls the root prefix, so divergence is bounded and recoverable.

6. **#71 (PARTIAL, LOW — perf only):** A per-plan memoization cache removes the real double-count;
   the audio/photo finder full-tree walks remain, at modest inherent cost.

7. **#17 bridge-layer test gap (CLOSED but untested at bridge):** The bridge.py mixed-model
   preflight refresh is fixed in code but only exercisable with a live Resolve, so it has no
   dedicated unit test (the engine-side equivalent gate is tested).

8. **Render-side behaviors require live Resolve (untestable in unit suite):** `UseUniqueFilenames`
   is deliberately set to **False** (per-card *directories*, not Resolve-suffixed filenames,
   prevent cross-card overwrite — True would break `_post_render_cleanup` exact-stem verification);
   guarded only at source level by `UseUniqueFilenamesGuardTests`. The actual
   `SetRenderSettings`/`TargetDir` calls and the bridge preflight card-label refresh path can only
   be validated against a running DaVinci Resolve Studio.

9. **Whole-card clock reset mis-dating:** If an *entire* card's clock is reset (all clips share
   one wrong date), there is no outlier to drop and no ancestor/clip date to prefer — the median
   equals the wrong date and the card is filed under that date. The outlier-removal heuristic only
   protects against a *minority* of misclocked clips. By design; surfaced to the user via the
   date in the reorg plan preview.
