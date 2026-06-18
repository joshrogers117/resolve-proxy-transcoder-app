# Implementation Plan — Bulletproof Camera Detection & Folder Reorganization

Derived from `AUDIT-FINDINGS.md` (78 confirmed findings: 1 critical, 24 high, 25 medium, 28 low; 36 flagged data-loss). Finding numbers below (`#N`) reference that file.

## The core problem (root causes, not symptoms)

The detection layer and the file-moving layer are **decoupled by a single trusted string** (`detection.camera_label`). The engine never reads detection *confidence*, *candidates*, or *conflicts* — it takes the label and uses it, unsanitized, as a literal folder path that `os.rename` moves irreplaceable original media into. Almost every data-loss finding is a consequence of this one design gap plus its siblings:

- **RC-A — No safety gate.** Low-confidence / conflicting / generic / unknown classifications are moved anyway. (#1, #15, #16, #31)
- **RC-B — Labels → paths with no sanitization/validation.** Garbage headers, a unit letter `"A"`, `/` or `..`, 200-char strings all become folder names. (#6, #7, #16, #60)
- **RC-C — Misidentification.** Detectors over-claim (ARRI grabs Canon/Sony/BMD via shared cinema naming + generic ALE) or under-claim (ARRI ProRes `.mov` dropped entirely). Resolve metadata clobbers good labels; wrong model-map ordering (FX30→FX3). (#0, #2, #3, #4, #5, #8, #9, #17, #28)
- **RC-D — Date inference is greedy & unvalidated.** Any `20\d{6}` substring or trailing 6 digits becomes a date; no calendar check; 2-digit year hard-coded to 20xx; `min()` poisoned by outliers; job/volume names beat clip-embedded dates. (#18, #19, #32, #33, #34, #43, #63, #64)
- **RC-E — Reorg walk-ups are greedy.** Recorder regexes fire on job/volume numbers; audio/photo walk-ups engulf reel-named video folders; DNG sequences misrouted; MP3 matched by date only. (#10, #11, #12, #13, #14, #41, #42)
- **RC-F — The move/undo transaction is not crash-safe.** Log written only after ALL moves; daemon thread, no cancel; no fsync; undo can't run from a partial log and won't refuse to clobber. **Single most dangerous area.** (#21, #22, #40, #44, #45, #66, #73, #75)
- **RC-G — Weak collision handling.** Case-insensitive FS collisions undetected; duplicate-card auto-suffixed instead of stopped; two cards share one `_Proxy` folder → cross-card overwrite. (#20, #23, #24, #36, #70)
- **RC-H — Scan fragility.** No `os.walk` error handler (silent subtree drop); false "complete" skips a card; no unclassified-media net. (#15, #46, #47, #48, #49)

**Design principle for all fixes: fail safe, not silent.** When the tool is not certain, it must *stop and surface for review*, never guess-and-move. Moving original media is the irreversible act; refusing to move is always recoverable.

---

## Phase 0 — Safety foundation + test harness (everything depends on this)

0.1 **Synthetic-fixture test harness** (`tests/`). Build fake card trees + tiny stub media files (correct headers/sidecars, a few KB each) for every brand and every adversarial scenario in the findings. Exercise `classify_media_file`, `build_reorganize_plan`, `execute_reorganize`, `undo_reorganize` against a temp dir — never real media. This is what makes "bulletproof" *verifiable* and guards every later change against regressions. Confirm engine modules import without Resolve (lazy-import).

0.2 **`sanitize_label()`** — single helper applied everywhere a label becomes a path component: strip separators/`..`, collapse whitespace to `_`, restrict charset, cap length (~40), fall back to generic ecosystem name if empty. (RC-B: #6, #7, #16, #60)

0.3 **Confidence propagation + needs-review gate.** Carry `confidence` / `candidates` / `conflict_reason` from `CameraDetectionResult` onto the clip and up to the card. The engine **refuses to auto-route** any card that is `conflicting`, below `strong`, generic-ecosystem-only, or whose clips disagree on model — flags `needs_review` with candidates. (RC-A/C: #1, #15, #16, #17, #31)

0.4 **Crash-safe transactional reorg log.** Write `_reorganize_log.json` with the full planned move list (`status: pending`) **before the first move**; update + `flush()`+`os.fsync()` per move (success/fail) + fsync the directory; undo runs from a partial log and refuses to overwrite an occupied source. Run reorg on a **non-daemon** thread with a cancel hook; wire reorg into interrupt handling. (RC-F: #21, #22, #40, #44, #45, #66, #73, #75)

**Checkpoint:** git commit. Harness green on existing behavior + new safety primitives.

## Phase 1 — Camera misidentification

1.1 Resolve-evidence overwrite guards: only replace a label when new is ≥ specific or old is generic; iterate model maps **longest-first** everywhere; reject junk/unit-letter strings (`^[A-Z]\d{0,2}$`, len<3). (#0, #9, #16)
1.2 CRM/MXF/XML model parsing: anchor & length-cap captures, validate token shape, fall back to generic on garbage. (#6, #55, #56, #62)
1.3 ARRI discipline: require a *positive* ARRI signal (header ALEXA/AMIRA or ALE `Camera_model`) before claiming ARRI on shared cinema naming; ALE-present alone ≤ inferred; match ALE rows **per-clip**; add `.mov`-without-ALE header fallback so ARRI ProRes is never dropped. (#2, #3, #4, #5, #8, #54)
1.4 Canon MXF header probe on stripped drives so flattened Canon isn't stolen by ARRI. (#8)
1.5 Sony clip-XML hijack guard (don't claim Sony for any `.mxf` with a coincidental `{stem}M01.XML`); ordering fix. (#28, #29)

**Checkpoint:** git commit. New misidentification fixtures green.

## Phase 2 — Date inference hardening

Validate every parsed date via `datetime(y,m,d)` within a plausible window (≈2000..now+1); century-pivot 2-digit years; word boundaries (no 8-digit-substring matches); prefer clip-embedded over ancestor/job/volume; reject outliers before `min()` (use modal/median day of card). (RC-D: #18, #19, #32, #33, #34, #43, #63, #64)

**Checkpoint:** git commit.

## Phase 3 — Reorg safety: audio / photo / identity / collisions

3.1 Recorder detection only against the card's own (and immediate child) folder name + a recorder-context token; never ancestors/job/volume. (#10)
3.2 Walk-ups must not engulf non-pure subtrees: audio card_root must contain only audio+sidecars; photo card_root scoped to the photo-bearing subtree, not DCIM's grandparent. (#11, #12, #41)
3.3 DNG-sequence vs stills disambiguation; mirror PhotoDetector's DCIM stance. (#14)
3.4 MP3 companion matched by stem/reel to a specific recorder, not date-only; ambiguous → `Unknown_Recorder` + warning. (#13, #42)
3.5 **Unclassified-media safety net:** compute all media-bearing folders independently; refuse to move (loudly warn) any folder with media that is neither a known camera card, pure audio, nor pure photo. (#15)
3.6 Collisions: normalize dest keys with `os.path.normcase`/`resolve`; **hard-stop** on `duplicate_card` (require disambiguation), auto-suffix only harmless `duplicate_report`; re-check `os.path.exists` immediately before each `os.rename`; card-name-mismatch rename must not merge two distinct cards. (#20, #23, #36, #70)

**Checkpoint:** git commit.

## Phase 4 — Proxy & scan robustness

4.1 Scope proxy folders per card/offload (include `offload_index` on collision); `_detect_existing_proxies` never falls back to a shared label-only folder; cleanup strictly card-scoped; `UseUniqueFilenames` or distinct subfolders for duplicate basenames. (#24, #46, #49)
4.2 `os.walk(onerror=...)` so permission errors surface instead of silently dropping subtrees. (#47)
4.3 Proxy "complete" status needs more than filename-stem match (count/size sanity). (#48, #77)

**Checkpoint:** git commit.

## Phase 5 — UI surfacing + long tail

5.1 Swift: surface `needs_review` cards (candidates, conflict reason) and require explicit camera assignment before reorg/render can proceed for those cards. (consumes Phase 0.3)
5.2 Low-severity correctness + inefficiency cleanups (#50–#77 not already covered): RED serial regex, BMD UTF-16/seam, dead code, O(files) double-walks, TOCTOU notes, etc.

**Checkpoint:** git commit. Full harness green.

---

## Execution rules
- Git commit at every checkpoint; each commit message references the findings it closes. Never `git push` unless asked.
- No real media is ever touched by tests — temp dirs + stub files only.
- Each phase: implement → run harness → adversarially verify the high-risk changes with a subagent → commit.
- Refuse-to-move beats guess-and-move, always.
