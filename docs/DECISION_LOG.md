# NEXUS AI — Architecture Decision Log

**Status:** Canonical historical record; revision 15 effective 2026-10-26
**r15 scope:** observability decision (D-0031; board `task-274`, branch `arena/task-274-langsmith-tracing`): opt-in LangSmith tracing behind a fail-closed, default-off switch — the switch, the never-fatal bootstrap, the visible-skip connectivity smoke, and the retirement of the orphan smoke workflow registration left by a deleted branch.  
**r14 scope:** review closeout of the task-270 P1 layer (D-0028; session `arena/525960ca-nexus-ai-agent`, PR#219): the seven CodeRabbit findings closed as code — destructive PostgreSQL test data safety, one persistent referral identity, moderation coverage for commands and media captions, `/vision` caption dispatch, serialised `sync_engine` first use, UTC-anchored dashboard timestamps, and the `TelegramId` documentation — each with a failing-first regression test.  
**r13 scope:** full-audit remediation (D-0026; session `arena/26f7d958-nexus-ai-agent`, board `task-270`): the sixteen findings of the 2026-10-15 full audit (PR#198 comments 6190228525/6190229601) closed as code, not prose — the `main` message-path crash, one database per deployment, the last ten canned commands, declared dependencies, the fail-closed dashboard, the non-blocking updater, CI hygiene, single table definitions, hashes/codes/timestamps, explicit imports — each with a regression test.  
**r12 scope:** product-direction decision (D-0025): the Nagar creative backbone is an intent-first loop (Intent → Creative Graph → Capability Compiler → CommandBus → render lane → verification → artifact + lineage), not a feature. The first vertical slice — the in-memory, single-project intent loop over the existing operation matrix — is implemented in `creative/spine/` with its own boundary and mutation guards; reference reverse engineering ships as the first *capability* over it (heuristic port, low confidence, never a copy). Direction record: `docs/architecture/CREATIVE_DIRECTION.md`.  
**r11 scope:** S3/S5 adversarial closure of the security-boundary salvage (D-0016; session `arena/01a0d563-nexus-ai-agent`, PR#79): 5 proven defects closed, 12/12 mutation-killed.  
**r10 scope:** security-boundary truth salvage (D-0015; PR#76 head `5b17a70` carried into PR#79): S1–S5 real deltas fixed, 9/9 mutation-killed.  
**r9 scope:** Gate 2 canonical command + capability reconciliation, board task-179 (session `arena/01a0d43c-nexus-ai-agent`): the v1/v2 contract conflict resolved to one canonical contract (D-0013); see `architecture/COMMAND_CAPABILITY_CONTRACT.md` and `architecture/adr/0005-canonical-command-capability-contract.md` for evidence, scoring, and limits.  
**r8 scope:** owner-directed P0 stabilization day (session `arena/01a0d23e-nexus-ai-agent`, board claims task-165/166/167): the legacy `/creative/*` HTTP lane disposition (D-0010), wiring the creative studio surface onto the canonical chain (D-0011), and verifiable backup success (D-0012). Evidence root: `docs/audits/P0_STABILIZATION_2026-09-24.md`.

**Scope:** Architectural, operational, and roadmap decisions from Phase 0 through the released v3.13.0 baseline (P0 week-1 security batch + feature-engine wiring), the accepted Phase 6 Nagar design, the implemented Nagar Waves 1–3 (2a substrate, 2b pack, 2c render lane, 3 image generation) and the owner decisions that sequence what comes next.  
**Main baseline for this revision:** `93cee5e` (the PR#34 squash merge — P0 week-1 security batch; PR#35 lint rescue merged on top). The live head may have advanced; consult `git log origin/main`.  
**Current release baseline:** `v3.13.0` (cut by the repo-hygiene housekeeping PR that carries this revision).

**Revision history**
- **r18 (2026-12-04, same round — evidence rule, no runtime change):** the four guards this round added or rewrote are now proved *by removal*. `scripts/run_remediation_guard_mutations.py` runs 12 AST mutants over the identity binding (G1), the media-source staging helper (G2), the auth-first route (G3) and the fixed error codes (G4), judging each mutant with the suite that owns the guard and requiring each group's baseline to be green first. Result: 11 `VALID_KILL`, 0 unexplained survivors, 1 documented equivalent (the open-time size budget, because the in-copy budget raises the identical `SOURCE_TOO_LARGE` code for the same input). Pinned as the `remediation-guard-mutations` CI job. The campaign immediately found three defects in the round's own tests, all fixed here: the G2 concurrent-writer test could be satisfied by the size budget instead of the identity comparison (and failed about one run in ten under load), and neither the before/after `fstat` nor the in-copy budget had an assertion that only it could satisfy.
- **r17 (2026-12-04, v3.13.0 remediation round — owner-directed, single PR):** eight T0 defects from the post-merge audit closed as code, each with a failing-first test. **ID-1:** the real-media slice took `actor_id`/`actor_role` from the JSON body, so any holder of the shared dashboard bearer could execute as any registered actor; the actor is now resolved only by `resolve_caller_identity()` (the single actor/role binding mechanism, Invariant 19) and the render role is still the durable `media_slice_actors` row read inside `BEGIN IMMEDIATE`. **FS-1:** `NEXUS_MEDIA_INPUT_ROOT` is now the one readable directory; outside-root, missing, symlink, directory and FIFO answer one identical `422 SOURCE_REJECTED` (no existence oracle), and the file is opened once with `O_NOFOLLOW` and streamed into a private staging copy so a swap between the hash and the decode is impossible. **AF-1:** the PR #383 `_AuthFirstRoute` mechanism was lifted into `api/auth_first_route.py` and applied to every credential-protected POST router; 40 of 44 POST routes now answer 401 before the body is parsed, and the four exceptions are pinned with reasons. **LK-1:** eleven `HTTPException` sites that interpolated an exception caught by a broad `except` were replaced with a closed vocabulary of fixed codes (`api/safe_errors.py`) plus a server-side `logging.exception`; the worst leaked a workspace path from an `OSError`. **KY-1:** signing keys move out of the database. **BK-1:** the `backup-db` job can no longer be green and silent (see `docs/ops/PRODUCTION_BACKUP_RUNBOOK.md`; issue #85 stays open). **CI-1:** the `test` and `python-parity` caps were raised 75 → 110 minutes; nothing was sharded, retried or skipped.
- **r16 (2026-11-03, creative-boundary hardening):** adversarial re-audit of the D-0036 redelivery boundary closed two residual gaps as code — the worker now `lstat`s the workspace node before resolving it (a workspace symlink to another `creative_*` directory inside the root was laundered into the victim), and `_ensure_private_directory` repairs an existing private directory it owns to `0o700` (`mkdir(mode=0o700, exist_ok=True)` never re-modes an existing directory). Failing-first regressions + mutation probes (campaign 12/12); the redelivery campaign is now wired into the `trust-mutations` CI lane.
- **r1 (2026-09-20, PR#14):** initial canonical log — phase history, core rejections, Nagar acceptance, numbering families.
- **r2 (2026-09-20):** added the Cognee and manual-Neon-keep-alive rejections, sharpened the "Nexus World" rejection (3-D world model + alleged quantum decision algorithms), converted the zombie-branch list into a per-branch disposition table with the required manual-deletion note, added the old-continuum `Phase D/E` numbering row, mapped every numbering family onto the final seven-phase roadmap, and recorded an open-PR snapshot.
- **r3 (2026-09-20, PR#19 + the v3.10.0 release commit):** recorded the implemented Nagar Wave 1 core as an accepted decision, moved the release baseline to `v3.10.0`, corrected the Phase 6 “implementation has not started” status, added the PR#18/PR#19 rows to the PR snapshot, marked the D1–D4 bundle as merged (`d9f5cf9`), and locked the Celery/Redis scan result into the record.
- **r4 (2026-09-20, PR#21 + the Wave 2 slideshow pack):** recorded Nagar Wave 2 — the capability-pack substrate and the slideshow pack — as an accepted and implemented decision, including the “evidence above the bus, pure handlers inside it” split, the additive state extension (`Project.assets` / `Clip.effects` / `AssetRecord` / `EffectLayerRef`), the level assignments of the five new operations, and the dependency verdicts (librosa deferred, Real-ESRGAN deferred, hosted image *generation* left out of the render path).
- **r5 (2026-09-20, PR#23):** recorded Nagar Wave 2c — the render lane (pure `RenderIR` → filtergraph → argv, one FFmpeg process, staging publish, measured evidence) — as an accepted and implemented decision with its rejected alternatives (agent-authored filtergraphs, `-y` against the destination, trusting the plan's duration, a second `ffprobe` binary, encoding inside a handler, a Python video library).
- **r7 (2026-09-21, repo-hygiene pass — owner-directed, session `arena/01a0c484`):** release baseline moved to `v3.13.0` (the merged P0 week-1 security batch — README already described its behavior as v3.13.0 while VERSION/pyproject still said 3.12.0); docs reorganized without content loss (`docs/audits/`, `docs/history/`, `docs/ops/`, `docs/README.md` index); the broken root `termux_install.sh` removed and `scripts/termux_install.sh` repaired (canonical `nexus run-bot` entrypoint); PR #33 closed as superseded (security scope already delivered by merged PR #34; feature-wiring scope double-claims agent B's active lease — evidence: `mergeable=CONFLICTING`, head checks green but base-diverged), then **reopened the same day** when the `ci-gates-steward` board (15:21Z) re-designated it as the task-110 vehicle; 28 merged/closed remote branches deleted with per-branch dispositions below.
- **r6 (2026-09-20, v3.11.0 housekeeping PR):** moved the release baseline to `v3.11.0`; recorded two owner decisions — *image generation behind an adapter (Pollinations by default, Gemini opt-in)*, which resolves the open question left by Wave 2 item 7, and *Wave 2.5 (Telegram surface for the slideshow pack) precedes Wave 3*; corrected the Phase 6 status text to Waves 1–2c merged; updated the PR snapshot (PR#23 merged as `ebe995a`, PR#1/PR#2 closed); noted that the lifecycle PR1/PR2/PR3 line has been on `main` since PR#7 (`acdbcb7`, v3.6.0) — the roadmap file had still called it unmerged.
- **r10 (2026-09-24, security-boundary truth salvage):** PR#58's S1–S5 claims re-verified against main `035a896` — real deltas fixed on a fresh branch (dispatcher-true access guard incl. sync `check_update` + `ApplicationHandlerStop`, force-join SQL predicate + fail-closed-unbound, boundary redaction in both pipelines, Gemini `x-goog-api-key` everywhere, SSRF-safe legacy `video_url` download + `SafeAsyncTransport` stream fix), 9/9 mutation-killed; PR#58 stays unmerged evidence (D-0015).
- **r11 (2026-09-24, S3/S5 adversarial closure):** PR#76's own S3/S5 surfaces independently re-verified and 5 proven defects closed (stdlib traceback redaction, mapping/non-string arg redaction, Basic-scheme credentials, CGNAT 100.64.0.0/10, https-only scheme gate on redirect hops) — 12/12 mutation-killed; D-0016.
- **r15 (2026-10-26, opt-in tracing):** recorded the observability decision (D-0031): LangSmith tracing is off by default and the SDK already ships with core, boots fail-closed and never fatally, proves connectivity with a visible-skip smoke, and retires the orphan smoke workflow registration. Branch `arena/task-274-langsmith-tracing`; board `task-274`.
- **r14 (2026-10-17, review closeout of the P1 layer):** the seven findings of the PR#219 review closed with failing-first tests; a test that writes to `NEXUS_DATABASE_URL` needs an explicit second opt-in and may only ever delete rows it created. D-0028.  
- **r13 (2026-10-15, full-audit remediation):** owner-mandated remediation of audit findings A-01…A-13 on one branch with a regression test per fix; the audit itself (244 modules, 23 verified) remains the published evidence on PR#198. D-0026.  
- **r12 (2026-09-30, creative direction):** recorded the product frame (intent, not tools) and the backbone loop above the proven execution chain, then *built the first vertical slice* — the in-memory, single-project intent loop (typed intent → creative graph → capability compiler → CommandBus → artifact + evidence) in `creative/spine/`, with its own boundary and mutation guards. Reverse engineering, multiverse, social feedback, pack marketplace and style DNA stay deferred behind evidence-based triggers. Direction page: `docs/architecture/CREATIVE_DIRECTION.md`; D-0025.  
- **r8 (2026-09-24, P0 stabilization day):** D-0010 legacy `/creative/*` HTTP lane = keep+harden (strictly harden-edged) on a deprecation track gated on open PR#58's SSRF scope, never a competitor pipeline; D-0011 `/edit` `/caption` `/grade` wired through the canonical chain with message-anchored idempotency, the bogus `mapper` handler key removed, honest op matrix (`lut`/`burnin` refused, not faked), all replies through the i18n catalog; D-0012 backup success must be measured and round-trip-verified, never asserted — plus the r8 coordination facts (task-106 superseded into task-166, task-164 narrowed to owner-secrets, docs number-resync against measured values: 57 registered ops).

This document is the single reference point for architectural decisions in this repository. A new decision must be appended here with its date, status, rationale, rejected alternatives, and repository evidence. Existing historical documents remain useful as detailed records, but this log is authoritative when summaries differ.

## How to Read This Log

A **decision** records an intentional choice, not merely an implementation detail. A decision may be superseded without being erased. When a later decision changes an earlier one, the newer entry must name the earlier entry and explain the transition. Dates below are repository dates from commit history or the owner-directed decision date recorded in the repository; they are not claims about an unrecorded conversational session.

## Phase History

### Phase 0 — Control plane and security foundation

**Period:** 2026-09-17 and earlier.  
**Status:** Complete on `main`.

Phase 0 established the control-plane foundation, repaired broken commands, applied baseline security fixes, and restored the quality gates. The project retained a modular application structure and treated runtime contracts, configuration boundaries, and testable operations as first-class concerns.

The phase also established the principle that operational behavior must be explicit and testable. Background execution, persistence, and destructive operations were not allowed to become hidden startup side effects.

### Phase 1 — Core product foundation

**Period:** 2026-08-31 onward.  
**Status:** Historical baseline; later phases build on it.

Phase 1 created the control-plane foundation, storage model, bot command surface, and initial application architecture. It provided the product substrate on which later LLM, lifecycle, deployment, and storage work was layered.

### Phase 2 — Provider-agnostic local LLM direction

**Period:** 2026-08-31 onward.  
**Status:** Proposed/partially represented by the still-open `feat/phase2-local-llm` branch; not treated as a reason to destabilize the mainline architecture.

The project kept a provider-agnostic LLM seam so that model providers could change without rewriting product flows. This did not authorize speculative infrastructure or a second product architecture.

### Phase 3 — Multi-provider routing and scale-to-zero deployment

**Date:** 2026-09-19.  
**Status:** Complete on `main`.

The project adopted multi-provider routing through `litellm.Router` and added a Telegram webhook run mode suitable for scale-to-zero deployment. The deployment decision explicitly accepted cold-start trade-offs and treated durable external storage as necessary for state that cannot live on ephemeral local disk.

### Phase 4 — Schema management and PostgreSQL/Neon support

**Period:** 2026-09-17 to 2026-09-19.  
**Status:** The schema-management work was merged through the Phase D/PR6 line; later lifecycle work continued on a separate branch lineage before Phase 5.

The project adopted Alembic-based schema management, PostgreSQL/Neon support, adoption checks, and fail-fast behavior on schema drift. Legacy SQLite adoption remained an explicit compatibility path rather than a reason to replay an initial migration over an existing database.

### Phase 5 — Durable storage and lifecycle operations

**Date:** 2026-09-20 baseline at `main` `994a509`, released as `v3.9.0`.  
**Status:** Complete on `main` before the Nagar integration.

Phase 5 added the Cloudflare R2 blob tier and scheduled maintenance. The lifecycle work established backend-aware checkpoint inspection and reconciliation, a PostgreSQL lifecycle index for the Neon path, golden fingerprints, kill-switch behavior, retention guards, and adversarial tests. The PostgreSQL lifecycle index was selected over a sidecar for the serverless path because local files are ephemeral there.

The post-Phase-5 mainline then accepted the modular-monolith foundation and the Nagar design through PR#13. The resulting `main` head is `db1ba541717dbc0ae4c26bf6e835881be6d015d1`.

### Phase 6 — Nagar architecture

**Date:** 2026-09-20.  
**Status:** Architecture accepted; **Wave 1 (“Green Cockpit” core) implemented and merged** through PR#19 (`ac6c25b`, released as v3.10.0); **Wave 2a/2b/2c (pack substrate, slideshow pack, render lane) implemented and merged** through PR#21 (`865780e`), PR#22 (`aa7b2f4`) and PR#23 (`ebe995a`, released as v3.11.0). Ten operations exist (five Wave 1, five slideshow). None is reachable from the Telegram bot yet — closing that gap is Wave 2.5 (see “Wave 2.5 — the Telegram surface for the slideshow pack precedes Wave 3”). The remaining 60 TDD operations are not implemented.

`docs/NAGAR_70_OPERATIONS_TDD.md` is accepted as the formal Phase 6 architecture document. Acceptance is limited to the design baseline. It does not authorize implementation work until the relevant operation contracts, ownership boundaries, and execution gates are separately approved.

The Nagar choice is based on three architectural properties. Commands are typed rather than simulated UI clicks. Content is stored and transported through content-addressed packs. Execution is divided into three explicit paths: **Preview**, **Analysis**, and **Master**. These choices make intent, reproducibility, and resource cost visible before an operation is executed.

This record was updated when Wave 1 landed: the five Wave 1 operations and their substrate are implemented (see “Nagar Wave 1 — Green Cockpit core implemented from the TDD baseline” under Accepted Architectural Decisions). The other 65 operations remain unimplemented, and each still requires its own contract, ownership boundary and decision before implementation.

## Rejected or Retired Decisions

### Multi-cloud “Leviathan” architecture

**Status:** Rejected.  
**Reason:** The proposed multi-cloud architecture introduced operational and consistency complexity without a demonstrated product consumer. The project instead keeps provider seams where they have a real consumer and avoids distributing the runtime merely to signal scale.

### Redis/BullMQ/Celery as a mandatory job system

**Status:** Rejected and superseded by the modular-monolith decision.  
**Reason:** An always-on external broker would violate the project’s modular-monolith and scale-to-zero constraints. It would add deployment, synchronization, and failure modes before the product had a requirement that justified them. Durable job hand-off is therefore owned by the application through `JobQueuePort` and the in-process SQLite adapter.

The rejection does not deny that a distributed queue could be appropriate in a future phase. Such a change would require a new decision, an explicit consumer, and updated port and operational contracts.

### Standalone `security/crypto.py` module

**Status:** Rejected/retired.  
**Reason:** The module had no real consumer. Keeping security code without a caller creates false assurance, increases maintenance surface, and encourages configuration that is not exercised. Security mechanisms belong at the boundary where the protected data or action is actually handled.

### Early pgvector adoption

**Status:** Rejected/retired.  
**Reason:** pgvector was considered premature before a real RAG consumer, query contract, and operational requirement existed. A storage extension without a product consumer would increase migration and deployment cost while leaving the application behavior unchanged.

### Cognee as the RAG/memory framework

**Status:** Rejected (never implemented).  
**Reason:** Cognee was evaluated as a replacement for the in-repo RAG stack, but no replacement was ever implemented: as of this revision the vector store remains `chromadb` and no pgvector (or Cognee) substitution has landed. Adopting an external memory framework without an implemented consumer and a query contract would have added a heavy dependency and an unowned data path. Revisiting it requires a new decision with a real consumer, an ingestion/query contract, and a migration plan for existing documents.

### Manual Neon keep-alive traffic

**Status:** Rejected.  
**Reason:** Sending synthetic "keep-alive" requests to prevent the Neon serverless instance from autosuspending was rejected: it masks the platform's actual behaviour, burns resources to fight the pricing model instead of designing for it, and adds a moving part that fails silently. The accepted alternative is the Phase 3 scale-to-zero posture — accept cold starts, keep all durable state in the database, and rely on `nexus migrate` / the Neon runbook for deterministic wake-and-repair on cold boot.

### “Nexus World” / Qwen rewrite

**Status:** Rejected.  
**Reason:** The proposal (“Nexus World”) combined a 3-D world model with alleged “quantum decision-making algorithms” for agent behaviour. The quantum claims were baseless — no algorithm, benchmark, or peer-reviewed basis was ever produced — and the 3-D layer had no product consumer. On top of that it demanded a broad rewrite without a justified product outcome, migration plan, or bounded scope. The project retained incremental, contract-first evolution instead.

## Accepted Architectural Decisions

### Modular monolith and in-process job queue

**Date:** 2026-09-20; accepted and merged through PR#13.  
**Evidence:** `R-001`, `R-026`; `docs/architecture/PORTS.md`; `src/nexus_ai_agent/adapters/in_process_job_queue.py`.

Background jobs remain inside the application process. The queue is durable through an application-owned SQLite table, while execution is scheduled on the current asyncio event loop. There is no mandatory Celery, Redis, or worker service. The `JobQueuePort` keeps the application contract explicit and leaves room for a future adapter without forcing distributed infrastructure today.

### Nagar as the formal Phase 6 architecture

**Date:** 2026-09-20; accepted by merge of PR#13.  
**Evidence:** `docs/NAGAR_70_OPERATIONS_TDD.md`.

Nagar is accepted as the Phase 6 design baseline because it makes operation intent explicit through typed commands, avoids brittle UI-click simulation, and uses content-addressed packs for reproducible content movement. Its three execution paths provide a controlled separation between cheap previews, analytical work, and authoritative master execution.

### Nagar Wave 1 — “Green Cockpit” core implemented from the TDD baseline

**Date:** 2026-09-20; implemented through PR#19 (merged as `ac6c25b`).  
**Status:** Accepted **and implemented**. This entry does not authorize any of the remaining operations.  
**Problem:** The Phase 6 architecture was accepted as a *design*, but no execution surface existed: there was no typed command envelope, no capability registry, no reference semantics, no atomic apply path and no undo contract. Implementing any single operation first would have meant inventing that substrate implicitly, one operation at a time.
**Decision:** Wave 1 implements exactly the substrate the TDD asks for first (executive summary, execution order step 1: “تثبیت Command Envelope، timecode_us، Registry، State revision و Undo برای Green Cockpit”) and nothing more — the models, the `Domain > Capability > OperationSpec` registry, the semantic reference resolver and the atomic command bus in `src/nexus_ai_agent/creative/studio/`, exposed through exactly five operations: `media.play`, `media.pause` (level A), `timeline.mark`, `timeline.split_at_playhead` (level B, non-destructive — the source `MediaRef` is never mutated), and `system.undo` (level A). The implementation follows `docs/NAGAR_70_OPERATIONS_TDD.md` directly; no operation outside the document was invented, and the catalog is pinned by an architecture gate.
**Consequences recorded for the future (in-code decisions that must not silently drift):**
- `state_hash` is **content-derived** — canonical JSON over `project_id`, `name` and `timeline` — and **excludes** `state_revision`, which stays monotonic. Undo therefore restores the exact previous hash, and revision+hash preconditions stay sound across undo cycles.
- References (`"اینجا"`, «۵ ثانیه قبل», absolute/relative/start/end, Arabic-Indic digits) are pinned **once at command receipt** with `captured_at_command=True`, before validation and application. No later stage may re-interpret an expression against a moved playhead.
- `timecode_us` is authoritative; `frame_number` is a derived convenience only (VFR is a documented black swan).
- Handlers are pure `(project, context) -> outcome` and never touch I/O. Atomicity depends on that purity: a failing handler leaves central state exactly as it was.
- The studio package stays UI-free and stdlib+pydantic-only; both properties are machine-enforced by `tests/architecture/test_nagar_studio_isolation.py`.
- `system.undo` skips its own `system.undo` records (classic NLE semantics), which is what makes repeated undo meaningful rather than self-consuming.
**Rejected alternatives:** re-interpreting references at apply time (non-replayable and racy); inverse-patch undo (a later optimization that must not change the snapshot-based contract); a separate error module (the typed error tree belongs beside the models it protects); UI-click simulation as the operation surface (already rejected in “Nagar as the formal Phase 6 architecture”).
**Impact on contracts:** the `nagar.command.v1` envelope, the A/B/C/D permission ladder, `EditTransaction` / `CommandResult` and `compute_state_hash()` are now live contracts. Any later change to them requires a new entry that names this one.
**Verification:** `tests/unit/test_nagar_wave1_green_cockpit.py` (33 tests — for every registered operation: command validates, applies on in-memory state, and undo restores the previous state hash) and `tests/architecture/test_nagar_studio_isolation.py` (3 gates — dependency allow-list, package boundary, exact Wave 1 catalog). Fresh gates on the PR head (`848a40a`): `ruff` (252 files), `mypy src` (159 files), `pytest -m "not slow"` = **460 passed / 20 skipped**; CI `test` (7m44s) and `migrate-postgres` (5m55s) green.
**Celery/Redis lock:** a repository-wide scan at this revision found **no live Celery or Redis reference** — no import under `src/`, no dependency in `pyproject.toml`, and no document claiming Celery-based background processing. The remaining mentions are intentional records only: the guard test `tests/architecture/test_modular_monolith.py`, the rejection entry and the modular-monolith decision in this log, `docs/architecture/PORTS.md` (“Redis/Celery are forbidden in the Modular Monolith”), and a historical v1.x changelog note. The modular-monolith decision stands unchanged.

### Nagar Wave 2 — packs are data, commands carry evidence

**Date:** 2026-09-20; substrate merged through PR#21 (`96ad952`, merge `865780e`), slideshow pack implemented on the Wave 2 branch.  
**Status:** Accepted **and implemented** for the eighth pack (`nexus.slideshow.compose`). This entry does not authorize any *other* pack or capability.  
**Problem:** The TDD declares packs to be declarative (“Manifest فقط Executorهای declarative، مدل‌ها، hash، مجوزها و محدودیت منابع را معرفی می‌کند. هیچ `post_install`، shell command یا entrypoint آزاد مجاز نیست”), but nothing enforced that, and the Wave 1 command bus requires **pure** handlers — which is incompatible with the obvious implementation of “scan these files, analyse these images, render this master” if that work is placed inside a handler.
**Decision:** Wave 2 splits the feature along one hard line.

1. **A pack is data plus registered adapter ids.** `src/nexus_ai_agent/creative/packs/` holds a strict, immutable `nexus.capability-pack.v1` manifest, a verifier that reports *every* finding, and a registry that refuses to let an external pack introduce an operation the runtime does not already know. Builtin packs register with *pending* capabilities and can only be activated once the live runtime knows all of them.
2. **I/O happens above the bus; evidence is pinned into the command.** Probing, hashing, beat detection, image analysis and (Wave 2c) encoding live in the `creative/slideshow/` adapter. The commands carry content-addressed `AssetEvidence`, `BeatGrid` and `ImageScore` records, so handlers stay pure `(project, context) -> outcome`, atomicity survives, and a command can be replayed verbatim.
3. **The pack's five operations are pure and explicitly levelled.** `slideshow.scan_assets` (B, registers hashed media and refuses a changed hash for a known id), `slideshow.score_images` (A, normalizes a score sheet and derives the narrative order — a hosted model may propose an order, the pack assigns roles), `slideshow.suggest_tone` (A, deterministic tempo/image-count heuristic), `slideshow.compose` (B, **one** atomic transaction that builds tracks, clips and effect layers), `slideshow.render` (C, records the produced master as a derived asset and requires `confirmed=true`).
4. **Canonical state grows additively.** `Project.assets`, `Clip.effects`, `Track.effects`, `AssetRecord`, `EffectLayerRef` (parameters **and** their content hash, `reversible=True`) and `compute_parameters_hash()` are added; `state_hash` now covers the asset registry. Wave 1 states remain valid, and the Wave 1 catalog (`build_wave1_registry()`) stays frozen — Wave 2 composes a new registry around it.
5. **Tone is data.** The shipped library is one JSON file with 14 templates (12 primary + 2 alternates) holding rhythm/transition/motion/color/audio/render parameters. It contains no filtergraph, no executable key, and adds no dependency (JSON, not YAML), which a gate enforces.
6. **Heavy dependencies stay out.** `librosa` 1.0.0 requires Python ≥ 3.12 while the project supports ≥ 3.10 and brings numba/llvmlite/scikit-learn; `realesrgan` 0.3.0 (2022) needs torch + basicsr + facexlib + gfpgan, and the ncnn route needs libomp/libvulkan. Neither enters the core: beat detection is a numpy energy-flux estimator behind the same `BeatGrid` contract, upscaling stays a *separate, optional* stage (never in the main render path), and `ffmpeg` stays the single declared external binary.
7. **Hosted analysis is fail-closed.** Gemini (or any hosted model) is used for *analysis* only, only when `NEXUS_SLIDESHOW_ALLOW_IMAGE_UPLOAD=1` is explicitly set, and only with downscaled (≤768 px) copies. Image *generation* is not part of this pack: current Google pricing lists **no free tier** for image-output models, so the free image path (Pollinations) stays the default and any change remains an owner decision.
**Rejected alternatives:** an "entrypoint"/hook manifest (arbitrary code by another name); letting a handler do the I/O (breaks atomicity — the bus could not roll back a half-written file); trusting a hosted model's ordering and roles (non-replayable and unauditable: the model proposes, the pack decides); storing effect parameters only as hashes (a render could not be reproduced from the state hash alone); YAML templates (a new dependency for a data file); librosa/Real-ESRGAN in the core (dependency weight and Python-version pressure on a light-studio project).
**Impact on contracts:** manifest schema + verification codes, `PackRegistry` activation semantics, the pack↔registry coherence requirement (a gate asserts the manifest's capabilities are exactly the operations the pack registers), the additive state models and the extended `state_hash` payload. Any change to these requires a new entry naming this one.
**Verification:** `tests/unit/test_pack_manifest_verify.py` (37 tests), `tests/unit/test_slideshow_pack.py`, `tests/unit/test_slideshow_engine.py` (real generated JPEG/WAV fixtures; only the hosted transport is mocked), `tests/unit/test_slideshow_cli.py`, `tests/architecture/test_pack_manifest_is_data_only.py` and `tests/architecture/test_slideshow_adapter_boundary.py`. Local gates on the Wave 2b tree: `ruff check`/`ruff format --check` (274 files), `mypy src` (172 files), `pytest -m "not slow"` = **602 passed / 20 skipped**.

### Nagar Wave 2c — the render lane: an IR, one encoder, measured evidence

**Date:** 2026-09-20; the slideshow pack merged through PR#22 (`a0c23e4`, merge `aa7b2f4`), the render lane implemented on the Wave 2c branch.  
**Status:** Accepted **and implemented**. This entry extends “Nagar Wave 2 — packs are data, commands carry evidence” and authorizes no other external binary or pack.  
**Problem:** Wave 2b produced a plan and a level-C operation that *records* a master, but nothing rendered one. The TDD's master lane requires that (a) the agent never writes FFmpeg syntax — the filtergraph is derived from a render IR, (b) a source or existing artifact is never overwritten (no `-y` against a user path), and (c) the result is reproducible from canonical state. Rendering also cannot live in the pure layers: `creative/studio/` and `creative/packs/` may not import `subprocess`, `shutil` or `os` at all, and an architecture gate enforces that.
**Decision:** the render lane is staged, and only its last step is impure.

1. **Parameters → IR (pure).** `render_ir_from_plan` maps the composed plan into a small dataclass IR: per-shot duration, camera move, grade, transition, audio fades, output profile. It contains no FFmpeg syntax.
2. **IR → filtergraph → argv (pure).** `build_filtergraph` and `build_command` derive both from the IR, so the exact encoder invocation is asserted in unit tests without running anything — and the command that runs is the command that was asserted.
3. **Crossfades are centred on the cut.** `xfade` consumes each transition from the tail of one clip and the head of the next, so both neighbours are authored half a transition longer than their slot. The extensions sum to exactly the transitions consumed (the master keeps the duration the pack promised), and every fade is centred on the boundary the planner chose — which is what lets a beat-aligned plan survive the render.
4. **One process, no shell, staging publish.** `encode` resolves exactly one binary (explicit override → `NEXUS_FFMPEG_BIN` → `PATH` → the `imageio-ffmpeg` wheel), runs `subprocess.run` with an argv list and no `shell=`, writes `.<name>.part.<ext>` and publishes by an atomic `Path.replace`. An existing destination is replaced only when the caller passes `overwrite=True`; a failure or timeout deletes the staging file and leaves nothing behind.
5. **Evidence is measured, not assumed.** `probe_video` reads duration, frame size and stream layout back out of the produced file *with the same allow-listed binary* (no second `ffprobe` dependency), and `render_from_files()` dispatches `slideshow.render` with `output_sha256`, the measured duration, the IR hash and the pre-render state hash. The encode happens *before* the command, so the bus stays pure and atomic and `system.undo` can take the record back without touching the file.
6. **The encoder stays a declared external binary.** `ffmpeg` remains the single binary the manifest names; `imageio-ffmpeg` is a dev/test extra (so the suite executes a genuine encode anywhere), never an application dependency, and no codec or container library enters the project.

**Rejected alternatives:** letting the agent or the CLI author filtergraph strings (unreviewable and unreproducible, and it would put syntax back into the pack); passing `-y` against the destination (a failed render could destroy an existing master); trusting the plan's duration instead of probing the produced file (a silently truncated render would be recorded as truth); adding `ffprobe` as a second required binary (a minimal install frequently lacks it); encoding inside the handler (breaks bus purity and atomicity); adding a Python video library such as `imageio`/`moviepy` (a dependency for a job one process already does correctly).
**Impact on contracts:** `RenderInput`'s evidence fields are now populated by measurement; the settings surface gains `NEXUS_FFMPEG_BIN` and `NEXUS_SLIDESHOW_RENDER_TIMEOUT`; the development extra gains `imageio-ffmpeg`; and `tests/architecture/test_slideshow_adapter_boundary.py` now pins that exactly one adapter module may spawn a process and may never use a shell. Any change to these requires a new entry naming this one.
**Verification:** `tests/unit/test_slideshow_render.py` (19 tests) — the pure IR/argv layer, typed failures (`FfmpegUnavailableError`, unusable resolution, missing media), overwrite refusal, staging cleanup, byte-identical re-encodes of the same IR, and **four genuine FFmpeg encodes**, including a 60-second master read back with `probe_video` and the CLI path. Local gates on the Wave 2c tree: `ruff check`/`ruff format --check` (276 files), `mypy src` (173 files), `pytest -m "not slow"` = **622 passed / 20 skipped**.

### Image generation behind an adapter — Pollinations by default, Gemini opt-in

**Date:** 2026-09-20; owner decision recorded with the v3.11.0 housekeeping PR.  
**Status:** Accepted — **not yet implemented**. This entry resolves the question that “Nagar Wave 2 — packs are data, commands carry evidence” (item 7) explicitly left to the owner. It authorizes the *shape* of the generation seam; the generation pack itself (Wave 3) still needs its own contract and lands only after Wave 2.5.  
**Problem:** Two generation paths exist or are wanted: the free, key-less Pollinations endpoint that the bot has used since v2.0.0 (`features/image_gen.py`), and Google's image-output models, for which the official price list shows **no free tier** (Nano Banana 2 Lite ≈ $0.034 per 1K image, Nano Banana 2 ≈ $0.067, Pro ≈ $0.134; verified 2026-09-20). Hard-wiring either one is wrong: Pollinations alone is a single point of failure with anonymous rate caps, throttling under load and possible watermarks; Gemini alone would make the free product cost money per image. Local diffusion models are not an option on the deployment targets (Koyeb scale-to-zero web instance, Termux/Android, a GPU-less Docker image), and the Wave 2 dependency verdict already keeps torch out of the core.  
**Decision:**

1. **Image generation is an adapter behind one contract.** A single provider-neutral seam (prompt + size/style/seed in, bytes + provenance — provider id, model id, seed, request digest — out) with one adapter per provider. The Nagar operation that consumes it (Wave 3) sees the contract, never a provider.
2. **Pollinations is the default adapter.** It needs no key and costs nothing, so the shipped configuration keeps the product free. Its limits (rate caps, throttling, watermark on the anonymous tier) are surfaced as typed failures and user-facing messages, not hidden retries.
3. **Gemini is opt-in behind a key and an explicit setting.** It activates only when both an API key and an explicit provider selection are present (the same fail-closed pattern as `NEXUS_SLIDESHOW_ANALYSIS_PROVIDER` / `NEXUS_SLIDESHOW_ALLOW_IMAGE_UPLOAD`); absent either, the code path is unreachable and no billable request can be made by accident.
4. **The core stays free.** No adapter may become a required dependency of the free path; a paid provider is never a fallback that engages silently when the free one fails — falling back to a billable provider is itself an explicit owner/user choice.
5. **Egress is declared truthfully.** A generation pack sends the *prompt* (never user media) to a provider, so its manifest declares that egress as a distinct permission rather than reusing `egress_media_optin`. Results are recorded as derived assets with provider/model/seed provenance (TDD black swan 6: reproducibility across model changes must be explicit).

**Rejected alternatives:** a local diffusion model (no GPU on any deployment target; torch already rejected for the core); Gemini as the default (no free tier for image output — the free product would start costing money per image); Pollinations hard-wired with no seam (single point of failure, and the second provider would arrive as a fork of the first); silent paid fallback (turns an outage into a bill); putting generation inside the slideshow pack (a different capability with different egress — it gets its own pack and decision).  
**Impact on contracts:** none yet on shipped code. When Wave 3 lands it must: add the seam under `application/ports/` next to `LLMPort`, register the pack with a prompt-egress permission, and route both adapters through the existing SSRF egress guard. Any change to this default/opt-in posture requires a new entry naming this one.  
**Verification plan:** contract tests executed against every adapter with the transport mocked (no network in the suite); a gate that the free configuration imports no paid client; an architecture test that the Gemini adapter is unreachable without both the key and the explicit selection.

### Wave 2.5 — the Telegram surface for the slideshow pack precedes Wave 3

**Date:** 2026-09-20; owner decision recorded with the v3.11.0 housekeeping PR.  
**Status:** Accepted — **implementation pending on its own branch and PR** (this entry is appended before implementation, as the lifecycle rule requires).  
**Problem:** After Waves 1–2c the studio has ten operations, a real render lane and a CLI, but no user can reach any of it: the bot and the API know nothing about Nagar. Starting Wave 3 (upscale + generation) would add capability to a surface nobody can use. The v3.11.0 verification report made this explicit and the owner agreed: **build the surface before the next feature.**  
**Decision:** Wave 2.5 connects the existing slideshow lane to the Telegram bot through the infrastructure that already exists, adding no new heavy dependency and no new external binary:

1. **A bot command** (`/slideshow`) collects the user's inputs (uploaded images, an optional caption/prompt) and validates them **before** anything is enqueued.
2. **Hard resource limits are enforced in the handler**, not in the worker: at most **5 images** and at most **30 seconds** of output per request (DoS containment — FFmpeg time is bounded by the smallest of these and by `NEXUS_SLIDESHOW_RENDER_TIMEOUT`). Anything larger is refused with a plain message.
3. **The request is a job, not an inline call.** The handler calls `JobQueuePort.enqueue("slideshow_render", payload)` on the durable in-process queue (D1–D4 line, PR#18); the Telegram handler returns immediately. No Celery/Redis — the modular-monolith decision stands.
4. **The in-process worker runs the Wave 2c lane unchanged** (`render_from_files()` → `RenderIR` → one FFmpeg process → measured evidence → `slideshow.render` through the bus). The worker does not grow a second render path.
5. **Completion uses the D4 completion hook**: on success the produced `master.mp4` is sent back to the requesting chat; on failure the typed error (`FfmpegUnavailableError`, unusable resolution, missing media, timeout, encoder failure) is rendered as a short user-facing message — **never a stack trace** — and the failure is logged with the redaction rules already in place.
6. **Verification is an end-to-end test**: at least one integration test drives enqueue → process → notify with the encoder's output file mocked, plus unit coverage of the limits and the error mapping.

**Rejected alternatives:** rendering inline in the handler (blocks the bot's event loop and Telegram's delivery window; a long encode would time out the update); a dedicated worker service (Celery/Redis — already rejected); exposing every studio operation to chat at once (a chat surface for a 70-operation catalog needs the agent/registry work that is not designed yet; one bounded command is the right first surface); skipping limits because the queue serialises work (the queue bounds *concurrency*, not *cost per job*).  
**Impact on contracts:** a new job type `slideshow_render` in the job registry; a new bot command; settings for the limits if they are made configurable. No change to the bus, the pack manifest, the render IR or `JobQueuePort`. Any deviation (a new binary, a new dependency, an inline render) requires a new entry naming this one.

### Wave 2.5 revision r7 — surface deltas recorded before implementation

**Date:** 2026-09-21; owner architecture directive of Wave 2.5 (Telegram ↔ Nagar wiring).  
**Status:** Accepted — names the "Wave 2.5 — the Telegram surface for the slideshow pack" entry above and revises it only where implementation contact demanded precision; everything not listed here stands unchanged.  
**Problem:** Drafting the wave against the live tree surfaced five points where the recorded decision needed either a correction of terminology or an explicit deviation: the pack's frozen target-duration set excludes 30 s; the proposed file layout (`bot/handlers/slideshow_handler.py`) would collide with the existing `bot/handlers.py` module; the architect's `render_slideshow(render_ir, output_path)` does not exist as such; `finally`-cleanup inside the worker would delete the master before the D4 notifier could send it; and the free-text argument of `/slideshow` has no consumer in the render lane (the plan takes images and a template, not a prompt).  
**Decision:**

1. **The pack gains one target duration: `30_000_000` µs is added to `TARGET_DURATIONS_US` and `TargetDurationUS`** (models.py; the set stays closed, CLI `--duration-min 1/2/5` untouched). The Wave 2.5 "at most 30 seconds" ceiling is only enforceable if 30 s is a representable plan target; every shot math (`MIN_SHOT_US`, image counts 1–5) validates at 30 s without touching the pure planner.
2. **File layout honors the repo, not the sketch:** `bot/slideshow_handlers.py` (PTB glue) and `bot/slideshow.py` (pure limits/sessions/message-mapping, no Telegram imports) beside the other `*_handlers.py` modules — a `bot/handlers/` package directory would shadow `bot/handlers.py` and break every existing import; a collision of two same-named modules is an import-system bug, not a naming preference.
3. **The worker calls the real entry point:** `creative/slideshow/worker_adapter.py` awaits `asyncio.to_thread(render_from_files, PlanningRequest(...), output_path=…)` — the same pure planning+encode function the CLI uses (Wave 2c lane unchanged, one FFmpeg process, evidence back through the bus). "render_slideshow" in the directive is read as this function; no second render path is born.
4. **Cleanup ownership follows delivery:** the worker `finally` deletes the Telegram-downloaded input images and a failed/partial output; a **successful** `master.mp4` is owned by the notifier, which removes it (with its workspace directory) after `send_document`, and a 24-hour age sweep inside the worker prunes what a crash orphaned. Deleting in the worker's `finally` unconditionally would remove the file before the completion hook runs.
5. **Free text is a name, not a prompt:** the `/slideshow` caption becomes `PlanningRequest.project_name` (≤ 60 chars, allow-listed characters), which is where such labels live in canonical state; the render lane has no prompt field and none is invented.
6. **The queue payload is a trust boundary:** the handler enforces the limits (≤ 5 images, 30 s fixed, resolution `1280x720`) as UX, and the worker's payload model re-validates the same envelope with `extra="ignore"` and typed failures — so a hand-crafted or CLI-drained payload cannot exceed the bot ceiling. The provider stays `NEXUS_SLIDESHOW_ANALYSIS_PROVIDER` (default `local`) and uploads stay gated by `NEXUS_SLIDESHOW_ALLOW_IMAGE_UPLOAD`; the bot flow cannot make a billable or egressing call.
7. **Failure vocabulary:** the worker returns `{"success": false, "error_code": …}` with codes `ffmpeg_unavailable | render_failed | unusable_image | invalid_request | internal`; `bot/slideshow.py` maps each to a short Persian user message (the architect's example: "❌ خطا در ساخت ویدیو: فرمت تصویر پشتیبانی نمی‌شود"). No path, traceback or raw exception text crosses into the chat.

**Rejected alternatives:** a `bot/handlers/` package (breaks `nexus_ai_agent.bot.handlers` resolution — see 2); widening the Literal to arbitrary ints (freezes the pack's owner-approved-duration invariant away); letting the payload choose duration above 30 s "for flexibility" (contradicts the recorded DoS limit); passing the caption as `prompt` into the analysis path (no such input exists; inventing one mutates the pack contract for cosmetics); deleting outputs in the worker `finally` (drops the product before delivery).  
**Impact on contracts:** `TARGET_DURATIONS_US`/`TargetDurationUS` grow additively (plans valid before stay valid); `nexus.worker.default_job_handlers()` gains `"slideshow_render"`; the job payload shape is defined by `SlideshowRenderPayload` in the adapter; `build_handlers()` gains a `CommandHandler("slideshow", …)` and a `MessageHandler(filters.PHOTO, …)`; `_build_job_completion_notifier` gains one `slideshow_render` branch. `JobQueuePort`, the bus, the manifest and the render IR are untouched.  
**Verification plan:** unit — 30 s plans compose and tile exactly (fixture images via `tests/unit/slideshow_media.py`), the session store caps/dedupes, the mapper covers every code; integration — real `InProcessJobQueue` round-trip with `render_from_files` mocked (success delivers and cleans, typed failures map to codes and clean); notifier — `telegram` stubbed as a `ModuleType` (the pattern in `test_in_process_job_queue.py`) asserting document-on-success / text-on-failure and silence without `chat_id`.

### Typed commands instead of UI clicks

**Status:** Accepted for Nagar.  
**Reason:** A typed command is inspectable, serializable, testable, and suitable for deterministic replay. UI clicks are presentation events and do not provide a stable operation contract.

### Content-addressed packs

**Status:** Accepted for Nagar.  
**Reason:** Content addressing makes identity independent from a mutable filename or UI location. It supports deduplication, integrity checks, reproducibility, and safe hand-off between Preview, Analysis, and Master paths.

### Preview, Analysis, and Master execution paths

**Status:** Accepted for Nagar.  
**Reason:** The paths separate intent validation from expensive analysis and from authoritative execution. Preview can be safe and inexpensive. Analysis can compute plans and diagnostics. Master is the only path allowed to perform the final operation under its explicit contract.

### Neon durability over local sidecars for the PostgreSQL path

**Date:** 2026-09-19.  
**Status:** Accepted for the PostgreSQL lifecycle index.  
**Reason:** Serverless instances do not provide durable local files across restarts. The lifecycle index therefore belongs in the same PostgreSQL database on the Neon path. SQLite continues to use its local sidecar where that is the selected backend.

### Human-triggered golden updates

**Status:** Accepted.  
**Reason:** Schema and checkpoint fingerprints describe compatibility boundaries. Updating them must be an explicit human action rather than an incidental test or startup side effect.

### Fail-fast drift handling

**Status:** Accepted.  
**Reason:** A database that does not match the expected schema must not be silently stamped or repaired. Fail-fast behavior makes the migration decision visible and prevents silent data-contract divergence.

## Branch and Numbering Disposition

### Zombie / abandoned branches

The following branches are historical, open, or abandoned proposals and are not part of the active mainline decision path. **They must be deleted manually on GitHub by the owner** — deletion is a remote administrative action and is deliberately not performed by documentation changes. **Update (r7, 2026-09-21):** the owner directed the repo-hygiene session to perform this deletion; all four are no longer present on the remote:

| Branch | Status | Reason / evidence |
|---|---|---|
| `trae/agent-FdzTxJ` | Rejected — duplicate | A parallel “Creative Studio MVP implementation” (`843f004`) stacked on the PR#9 merge point, superseded by the creative-studio line that actually merged through PR#10 (`62e25ce`). Never merged. |
| `feat/phase1-control-plane` | Abandoned — origin unclear | The “phase one control plane foundation” proposal (open as PR#1 historically). Never merged into `main`; its rate-limiter/control-plane ideas survive only as history. Treat as unowned. |
| `feat/phase2-local-llm` | Abandoned — stacked on an unmerged base | “Provider-agnostic local LLM engine” built **on top of the unmerged `feat/phase1-control-plane`**, so it can never merge cleanly. The underlying need (a provider seam) was satisfied properly by litellm routing in v3.7.0 (Phase 3). |
| `circleci-project-setup` | Irrelevant — CI platform cut | Only adds `.circleci/config.yml` (commits `265d6a0`, `2818d9d`). `.circleci/` does not exist on `main`; the project standardizes on GitHub Actions (`.github/workflows/ci.yml`, `maintenance.yml`). |

### Remote branch deletion — dispositions (r7, 2026-09-21)

Executed by the `repo-hygiene-2026-09-21` session on owner instruction. Each deletion was
verified against the GitHub compare API (`main...<head>`) before deletion. Preserved branches:
`main`, active session branches (`arena/01a0c316` — agent A active lease; `arena/01a0c34d` —
agent B, PR #32 open; `arena/01a0c3aa` — PR #33 archive, kept despite closure; `arena/01a0c460`
— agent E active work; `arena/01a0c484` — hygiene session).

| Branch | Evidence | Disposition |
|---|---|---|
| `arena/01a0ac24` | PR#3 merged | deleted (behind main) |
| `arena/01a0ae59` | 1 unique commit: C1 Postgres support — delivered via PR#7 lineage | deleted (superseded) |
| `arena/01a0af6a` | PR#4 merged | deleted (behind main) |
| `arena/01a0b0bf` | PR#6 merged | deleted (behind main) |
| `arena/01a0b123` | fully behind main (session rescued via `arena/01a0b1e8`) | deleted (behind main) |
| `arena/01a0b1e8` | 1 unique commit: rescue merge of Stage-1 + partial PR2 — delivered via PR#7 lineage | deleted (superseded) |
| `arena/01a0b5d7` | PR#7 merged; unique commit is bookkeeping only | deleted (superseded) |
| `arena/01a0bace` | PR#8 merged | deleted (behind main) |
| `arena/01a0bb1d` | PR#9 merged | deleted (behind main) |
| `arena/01a0bb93` | PR#10 merged | deleted (behind main) |
| `arena/01a0bd16` | PR#11 merged | deleted (behind main) |
| `arena/01a0bd99` | fully behind main | deleted (behind main) |
| `arena/01a0beae` | PR#15 closed — superseded by `feat/d1-d4-clean-rebuild` (PR#18) | deleted (closed-superseded) |
| `arena/01a0bf3b` | 3 unique commits, self-documented "already superseded by the merged main line" (wave-1 duplicate) | deleted (superseded) |
| `arena/01a0c0eb` | PR#26 + PR#27 merged | deleted (behind main) |
| `arena/01a0c05a` | PR#24 merged | deleted (behind main) |
| `arena/01a0c099` | PR#25 merged | deleted (behind main) |
| `arena/01a0c286` | PR#28 merged | deleted (behind main) |
| `arena/01a0c2d5` | PR#29 merged | deleted (behind main) |
| `arena/01a0c2ec` | 4 unique commits, self-archived "superseded by PR#29" | deleted (self-archived) |
| `arena/01a0c36f` | PR#31 merged (squash `c41b1b0`); pre-squash wave commits | deleted (delivered via squash) |
| `arena/01a0c3a0` | PR#34 merged (squash `93cee5e`) | deleted (delivered via squash) |
| `arena/01a0c3ca` | PR#35 merged; unique commit is board bookkeeping | deleted (delivered via squash) |
| `chore/release-v3.10.0` | PR#20 merged | deleted (behind main) |
| `docs/decision-log-history` | PR#17 merged | deleted (behind main) |
| `feat/nagar-wave1-green-cockpit` | PR#19 merged | deleted (behind main) |
| `feat/security-hardening` | PR#16 merged | deleted (behind main) |
| `feat/wave2a-pack-substrate` | PR#21 merged | deleted (behind main) |

### Pull-request snapshot at this revision (2026-09-20)

- **PR#12** — “Return to the modular monolith … + decisions D1–D4”: **CLOSED 2026-09-20** — its orphaned-history branch (`arena/01a0bdda-…`, no merge base with `main`) was deleted with the owner's approval; the D1–D4 logic is re-built cleanly on the post-PR#16 mainline instead (see `feat/d1-d4-clean-rebuild`).
- **PR#15** — re-implementation of D1–D4 on the in-process `JobQueuePort` architecture (single commit on the post-PR#14 mainline); **superseded by `feat/d1-d4-clean-rebuild`**, which carries the same reviewed content onto the current `main` (disposition: close in favour of the rebuild).
- **PR#16** — security hardening (CORS allowlist, fail-closed HMAC endpoint auth, SSRF/DNS-rebinding egress guard, log redaction): **MERGED 2026-09-20** (`4e92371`).
- **PR#18** — D1–D4 re-implemented cleanly on the post-PR#16 mainline (`feat/d1-d4-clean-rebuild`): **MERGED 2026-09-20** (`d9f5cf9`).
- **PR#19** — Nagar Phase 6 Wave 1 “Green Cockpit” core (`feat/nagar-wave1-green-cockpit`, head `848a40a`): **MERGED 2026-09-20** (`ac6c25b`), CI green (`test` + `migrate-postgres`).
- **PR#20** — v3.10.0 release (`chore/release-v3.10.0`, head `bab27e1`): **MERGED 2026-09-20** (`c550420`); semver-minor bump with the rationale recorded in the changelog, `/version` de-hardcoded, pyproject version drift fixed.
- **PR#21** — Nagar Phase 6 Wave 2a, the capability-pack substrate (`feat/wave2a-pack-substrate`, head `96ad952`): **MERGED 2026-09-20** (`865780e`), CI green (`test` 7m30s, `migrate-postgres` 6m7s).
- **PR#22** — Nagar Phase 6 Wave 2b, the slideshow pack (`feat/wave2b-slideshow-planning`, head `a0c23e4`): **MERGED 2026-09-20** (`aa7b2f4`), CI green (`test` 7m10s, `migrate-postgres` 6m12s).
- **PR#23** — Nagar Phase 6 Wave 2c, the render lane (`feat/wave2c-slideshow-render`, head `934f70b`): **MERGED 2026-09-20** (`ebe995a`), CI green (`test` ×2, `migrate-postgres` ×2); head branch deleted.
- **PR#1 / PR#2** — the abandoned `feat/phase1-control-plane` and `feat/phase2-local-llm` proposals: **CLOSED** (unmerged; see the zombie-branch table).
- **v3.11.0 housekeeping PR** (opened from the session branch `arena/01a0c05a-nexus-ai-agent`, 2026-09-20): release lock-step, continuum refresh, roadmap rewrite, this revision (r6). Wave 2.5 follows on its own PR once this one is merged.
- **PR#33** — “v3.13.0 — deliver the P0 security code, wire the dead engines, fix 4 production bugs” (`arena/01a0c3aa`): **CLOSED 2026-09-21 as superseded** — its security scope landed through merged PR#34 (`93cee5e`), its head was `CONFLICTING` with `main`, and its feature-wiring portion overlaps agent B's active `feature-wiring` lease (PR#32). **REOPENED the same day** after the `ci-gates-steward` board (15:21Z, merged via PR#36) designated it the **task-110 vehicle** (OTIO round-trip validation + ConversationStorePort adapter + manifest-signature spike); disposition: keep open, rebase on post-PR#36 main before merge.
- **PR#34** — P0 week-1 security batch + feature-engine wiring: **MERGED 2026-09-21** (`93cee5e`, squashed).
- **PR#35** — task-101 lint rescue: **MERGED 2026-09-21**; `main` CI green (run 35613892356).

The repository contains several numbering systems from different workstreams. They must not be interpreted as one chronological sequence. The final roadmap is the **seven-phase plan** documented above: Phase 0 (control plane/security) → 1 (core product) → 2 (local-LLM direction) → 3 (multi-provider routing, scale-to-zero) → 4 (schema management, PostgreSQL/Neon) → 5 (durable storage, lifecycle, R2) → 6 (Nagar creative studio, design accepted).

| Identifier family | Historical meaning | Current disposition | Maps to the final roadmap |
|---|---|---|---|
| `C1–C4` | Checkpoint/lifecycle composition and contract steps (PR2 line: hooks/reconciler, inspect slice, O1 observability, adversarial hardening) | Historical records; superseded by the final lifecycle baseline where applicable | Phase 5 (lifecycle, released v3.6.0) |
| `D1–D10` | Phase D schema management, migration, adoption, and PostgreSQL decisions (D7 pgvector and D8 token-encryption portions were **reverted** for having no consumer) | Historical records; not the same as the PR#12 D1–D4 labels | Phase 4 (schema/PostgreSQL, released v3.5.0) |
| Old continuum `Phase D` (aka “Leviathan”) | Workstream name for the Alembic + Postgres/Neon line in `ROADMAP_STATUS.md` and `.nexus/continuum.json` | Merged as v3.5.0 | Phase 4 |
| Old continuum `Phase E` | Referenced in some roadmap discussions; **no surviving artifact exists in the repository** | Undefined — treat any `Phase E` reference as having no recorded meaning; do not act on it | — |
| `S1/V1/L1/M0/T1` | Earlier roadmap or contract vocabulary | Historical labels; use the current decision entry and repository contract instead | Pre-Phase-0 vocabulary; no direct phase mapping |
| `R-0XX` (e.g. `R-001`, `R-026`) | Requirement identifiers cited by the modular-monolith decision (PR#13 lineage) | Citation labels only — **no `R-0XX` rows exist in `REQUIREMENTS_LEDGER.md`**; keep for traceability to that decision text | Phase 6 foundation (monolith basis of the Nagar baseline) |
| `PR#12 D1–D4` | A separate feature bundle for job resume, dead-code removal, PDF extraction, and Telegram notification | Cleanly re-implemented on the post-PR#16 mainline (`feat/d1-d4-clean-rebuild`): pending-only `resume_pending_jobs` + `nexus jobs resume`, `pypdf` extraction under the `pdf_extract` job type, fail-safe completion hook; `nightly_channel_management` dead code removed — port signatures untouched | Post-Phase-5 feature bundle — **merged via PR#18 (`d9f5cf9`)** |

These numbering families are now treated as historical labels inside the final seven-phase roadmap. A new decision must use a descriptive title and a unique date, and may include an identifier only when it improves traceability.

## Decision Lifecycle Going Forward

Every new architectural decision must be appended to this file before implementation begins. Each entry must state the date, status, problem, decision, rejected alternatives, impact on contracts, and verification plan. A decision that changes `main` must still follow the project rule that changes enter only through a Pull Request with green local and GitHub gates.

The current record deliberately separates **accepted architecture** from **implemented operations**. Nagar is accepted as the Phase 6 design. No execution operation should be implemented merely because the design has been recorded.

## References

[1]: https://github.com/bot523h/nexus-ai-agent/blob/main/docs/NAGAR_70_OPERATIONS_TDD.md "Nagar 70-operation technical design"
[2]: https://github.com/bot523h/nexus-ai-agent/blob/main/docs/architecture/PORTS.md "NEXUS architecture ports"
[3]: https://github.com/bot523h/nexus-ai-agent/blob/main/ROADMAP_STATUS.md "NEXUS roadmap status"
[4]: https://github.com/bot523h/nexus-ai-agent/blob/main/REQUIREMENTS_LEDGER.md "NEXUS requirements ledger"
[5]: https://github.com/bot523h/nexus-ai-agent/pull/13 "PR 13 — Nagar modular-monolith foundation"

## 2026-09-20 — Wave 3 image generation refinement

**Status:** Accepted for this session; verification recorded below as work completes.
**Problem:** The supplied checkout starts at `316ed33` (Wave 2.5). The five
reported local commits, push watchdog, `creative/image_gen/` adapters and
`ImageGenProvider` are absent. GitHub connectivity and an initial push of the
session branch succeeded. Do not invent or rewrite missing work.

**Decision:** Introduce a self-contained `creative/image_gen/` provider protocol,
Pollinations and Gemini HTTP adapters, bounded per-instance prompt-hash caches,
and bounded asynchronous retry with injectable HTTP transports. Gemini is
fail-closed behind operator `paid_tier` approval, checked before cache access;
log successful provider responses with explicit estimated costs, never secrets
or prompts. Do not claim failed/ambiguous requests are free. No fallback may
silently switch to a paid provider.

The bot and worker compose the provider, not the pack. `/imagine` explicitly
requests text egress; `/slideshow --slides N --fill <title>` consents to generate
only missing images, never uploads existing images, and remains opt-in. Keep
network work in the existing queue for slideshows, preserve five-image/30-second
limits, and preserve notifier-owned successful output cleanup.

**Rejected alternatives:** unbounded/global image caches, retries of validation
or authorization failures, implicit billing, new broker, new render lane,
wholesale dead-code deletion based solely on textual reference counts.
**Contracts:** additive provider API and optional slideshow payload fields;
existing `/image` and upload-only slideshow behavior remain compatible.
**Verification plan:** mock HTTP network/status failures and cost guards; test
three uploaded plus two generated images, consent and cleanup; enforce AST
import boundaries; run `make lint`, `make types`, `make test`. Clean only session
history, keep commits atomic and conventional, never rewrite shared mainline.

### Cleanup disposition

Repository-wide Ruff unused-import checks found no violations; no `# DEBUG`
comments or root `test_*.py` scripts were present. Removed stale root gate
reports, `test_story.png`, and the unreferenced downloaded font ZIP (the actual
`assets/fonts/Vazirmatn.ttf` remains). Replaced the print-only `tests/test_rtl.py`
manual script with `tests/unit/test_story_rtl.py`, using `tmp_path` and real
assertions. Ignore disposable gate reports/root render artifacts. Historical
roadmaps, TODO records, supported command handlers and fixtures are not dead
code merely because they are old; preserve them rather than guess at reachability.

### Implemented filenames, consent, limits and accounting

- `creative/image_gen/provider.py`: immutable request/result and asynchronous
  `ImageGenProvider` protocol. `pollinations_adapter.py` and `gemini_adapter.py`
  are HTTP adapters, not a new command-bus execution manifest. Shared transport
  mechanics live in `resilience.py`; no bot/storage imports, including transitive
  project dependencies. `tests/architecture/test_image_gen_boundary.py` resolves
  absolute/relative imports and tests the detector against prohibited examples.
- `application/image_generation.py` is the operator-settings composition root;
  provider and cache live for the process. Settings changes require a restart.
  `bot/handlers.py` registers `/imagine` without adding another Telegram module
  to the frozen import-boundary baseline. Existing `/image` is unchanged.
- The provider guard requires `paid_tier=True`, a key and a positive operator
  estimate. No automatic paid fallback. `/imagine` and `--fill` enforce the
  existing owner/allowlist policy; `/imagine` uses the existing request limiter.
- `bot/slideshow.py` parses leading `--slides N --fill` options. The flag provides
  consent without a second interaction; a number alone never grants it. Require
  at least one uploaded image and preserve the five-image/30-second queue limit.
  Titles remain subject to the existing 60-character grammar. Generation prompts
  add a distinct scene index; they do not include uploaded image bytes.
- `creative/slideshow/image_fill.py` generates the deficit before the existing
  render lane. `SlideshowRenderPayload` revalidates consent, prompt and counts
  at the queue boundary. Failures use `image_generation_failed`, not raw provider
  exceptions. No change to pack manifests, `JobQueuePort` or the render IR.
- Cleanup: generated files are `generated_<index>_<uuid>.<verified image extension>`
  inside the existing `slideshow_<user>_<job>` workspace. Partial generation is
  removed on exceptions/cancellation; the worker deletes all input images after
  rendering. `master.mp4` is retained only on success for notifier-owned delivery
  and deletion; existing 24-hour stale-workspace pruning remains in place.
- Cache: SHA-256 of provider/model/all request fields, per-instance TTL of one
  hour, 16-entry and 32-MiB LRU limits. Immutable validated image bytes, not paths
  that another job can delete. Serialize requests per adapter to prevent duplicate
  in-flight generation. Never cache failures or bypass billing authorization.
- Retry: three attempts by default (configurable internally within 1–5), async
  exponential delay plus jitter, capped numeric Retry-After; only transport,
  429 and 5xx failures. No redirects, arbitrary endpoints or raw HTTP exceptions
  at the application boundary; responses/images have byte limits and Pillow
  verifies image structure. Gemini honors supported aspect ratios, not a promise
  of exact pixel dimensions, and rejects unsupported seeds.
- Accounting: `image_generation_cost` logs an explicit **estimate per successful
  HTTP response**, including undecodable responses; guards and cache hits emit
  none. Network ambiguity is not proof of zero billing. No assertion that these
  logs form a provider invoice, budget limit or exactly-once billing guarantee.

**Verification so far:** 48 offline adapter cases, real handler registration and
queue integration tests, and 40 architecture tests pass. All source types pass.
No live Pollinations/Gemini requests or paid operations were performed. Final
whole-repository gates and Git synchronization are recorded after sanitization.

### History sanitization and final local gates (2026-09-20)

Interactive autosquash (`GIT_SEQUENCE_EDITOR=true git rebase -i --autosquash
HEAD~8`) folded the access-control follow-up into the slideshow feature commit.
The seven substantive phase commits were retained with Conventional Commit
messages; no mainline commit was rewritten and the already-pushed baseline
remained an ancestor. A pre-rebase bundle was kept in Git's local metadata as a
recovery aid, not as a tracked artifact. Dates were not fabricated.

Final verification on Python 3.11.2 in the local `.venv`:

- `make lint`: passed; Ruff checks and formatting, 295 files.
- `make types`: passed; 184 source files.
- `make test`: passed; **742 passed, 20 skipped**, repeated with `-rs` to inspect
  skips. All 20 require PostgreSQL / `NEXUS_DATABASE_URL`; the GitHub workflow's
  dedicated PostgreSQL job remains the external-service verification gate.
- One upstream Starlette/AnyIO deprecation warning; no test failures. An initial
  run also reported a non-fatal LiteLLM remote-price-map connection warning.
- `git diff --check`: passed. No root `test_*.py`, generated images, downloaded
  archives or stale gate-output reports remain tracked.

Commands use `.venv/bin` on PATH. The test environment did not install the heavy
`llama-cpp-python` / `sentence-transformers` runtime stacks; this session does not
claim live local-model inference, live hosted image-provider availability, or
real-account billing verification. The complete non-slow repository suite above
was run unchanged (no tests disabled or marks added to make the gates pass).
The final verification record is committed before the last push/PR update.

## 2026-09-21 — v3.12.0 release metadata after Waves 2.5 and 3

**Status:** Accepted; separate release PR, pending review/merge.
**Problem:** PR#26 merged as `52329e6022a0bdd9f3f9e287da581b752204c811`,
following Wave 2.5 in PR#25 (`316ed33`), but VERSION and pyproject still report
3.11.0 and the changelog has no released entry for either user-facing addition.
New commands/providers must not ship silently under the old minor version.

**Decision:** Follow the PR#24 housekeeping pattern: synchronize VERSION and
pyproject at **3.12.0**, move Wave 2.5's Unreleased notes into a dated 3.12.0
entry, add Wave 3 notes, and refresh README, roadmap and continuum. This is a
backward-compatible **minor**, not a patch (new `/imagine`, provider adapters and
optional slideshow autofill) or major (no removed command, changed existing
payload requirement or schema migration). The optional local upscale stage is
still unimplemented and is explicitly excluded from the release scope.

**Rejected alternatives:** keep 3.11.0 unchanged; record only a changelog note
without changing installed package metadata; claim all planned Wave 3 work is
complete; fold release bookkeeping into the already-approved feature PR.
**Contracts:** metadata/documentation only; no runtime code, dependency version,
pack minimum-version requirement, database schema, golden or public port change.
`/version` continues reading installed distribution metadata; refresh the editable
installation before testing it. No tag or hosted GitHub Release is created by
this PR, and it must not auto-merge under the authorization for PR#26.

**Pre-merge evidence:** On the exact PR#26 head `471803c`, all three local gates
were re-run in a fresh Python 3.11.2 environment with Ruff/mypy/pytest caches
disabled: lint (295 files), types (184 files), tests (742 passed / 20 PostgreSQL
skips). Actual GitHub runs `35542282107` (pull_request) and `35542278734` (push)
completed successfully, each with both `test` and `migrate-postgres` jobs. The
merge was head-locked to the tested commit; see the PR#26 verification comment.
**Verification plan:** rerun all three gates after reinstalling version metadata,
verify `nexus continuum verify` and version lock-step; let real CI run on the
release PR. Keep the existing session branch, fast-forwarded to the merged main,
so the new PR contains one release commit only and no duplicate feature changes.

**Release-local results:** all three gates passed after refreshing the editable
installation: lint 295 files, types 184 files, tests **742 passed / 20
PostgreSQL-dependent skips** (one upstream deprecation warning). VERSION,
pyproject, installed metadata and `/version` all report 3.12.0.
`nexus continuum verify` passed with 649 AST-counted test functions.
The first release-suite attempt exposed an existing network-timing flake: a
LiteLLM background remote-cost-map warning entered the CLI runner's captured JSON
and failed `test_plan_command_emits_the_plan_as_json` (741 passed, one failed).
The full rerun used the dependency's documented
`LITELLM_LOCAL_MODEL_COST_MAP=True` to read its packaged price map; no source,
test assertions, skip marks or CI workflow were changed to conceal the failure.
Hosted CI for the release commit must still be observed independently.

## 2026-09-21 — Nagar Wave 3 local upscale: optional FFmpeg Lanczos stage

**Status:** Accepted by the owner and implemented; pending PR review/merge.

**Problem:** The slideshow pack can compose and render stills, but it has no
explicit, auditable way to enlarge a low-resolution source before planning. A
model-based upscaler would add a large runtime/model download and violate the
light adapter boundary; silently scaling inside the main render would also hide
a separate derived-media operation from the command history.

**Decision:** Add `slideshow.upscale` as a level-B reversible operation. FFmpeg
runs above the pure command bus and pins measured source/output hashes and
sizes into the command; the handler records a derived image with its parent and
Lanczos provenance. The adapter emits a lossless PNG via the allow-listed
`scale=<width>:<height>:flags=lanczos` filter, uses argv without a shell,
protects the source and existing destinations, writes through a staging file,
and caps scale/dimensions at 4x and roughly 8K pixels. The opt-in Telegram
surface is `/slideshow --upscale 2 <title>`; it executes inside the existing
bounded queue workspace before planning/render and is never inferred. The
standalone adapter also accepts an exact target resolution. There is no new
runtime dependency or external binary: the existing FFmpeg resolver remains
the only process boundary.

**Rejected alternatives:** Real-ESRGAN, torch or ONNX Runtime in this stage
(model/runtime weight and deployment pressure); adding upscale to `/imagine`
(which would put local FFmpeg work into that command's direct hosted-generation
response path); implicit upscale on every render; lossy JPEG output; shell
commands or agent-authored filtergraphs; overwriting uploaded source media.
Model-based super-resolution remains a later optional pack, not a quality claim
made by Lanczos interpolation.

**Impact on contracts:** the slideshow manifest advances to pack version 0.2.0
and declares six capabilities; the frozen Wave 1 registry remains unchanged.
The FFmpeg adapter still contains the repository's sole subprocess call site,
now shared by render/probe/upscale argv. Existing `/slideshow` requests and job
payloads remain valid because `upscale_factor` is optional. VERSION, pyproject,
release files, migrations and workflows are unchanged.

**Verification:** `tests/unit/test_slideshow_upscale.py` runs genuine FFmpeg on
a generated 8x6 PNG and reads back a 16x12 lossless PNG; it also covers exact
resolution, bounded dimensions, overwrite protection, level B, derived-parent
provenance and undo. Command parsing/payload, manifest/catalog coherence and
the one-spawner architecture gate are covered by the existing suites extended
for the sixth operation. Final Ruff, mypy and non-slow pytest results are
recorded on the implementation commit and must be independently confirmed by
GitHub CI before merge.

## 2026-09-21 — Nagar Wave 4a: Caption pack substrate (nexus.language.caption)

**Status:** Accepted by the owner and implemented; pending PR review/merge.

**Problem:** Video creation and playback in Nagar requires captioning capabilities
(speech-to-text, timestamps, Persian/RTL subtitles). However, introducing heavy
deep-learning frameworks (WhisperX, Faster-Whisper, PyTorch, pyannote) immediately
drags massive binary weights, GPU memory pressure, and deployment friction.

**Decision:** Implement Wave 4a strictly as a pure substrate without adding any
heavy dependencies or modifying pyproject.toml:
1. **Manifest:** Add `nexus.language.caption` pack manifest (`pack.manifest.json`)
   declaring 10 capabilities (TDD Section 2.5), data-only, with fail-closed security.
2. **Typed models:** Add `TranscriptSegment`, `WordTiming`, `SpeakerTurn`,
   `TranscriptRef`, and `CaptionAsset` using pydantic models and microsecond timecodes.
3. **Pure operations:** Register `caption.transcribe` (Level A, IMMEDIATE) and
   `caption.generate_srt` (Level B, REVERSIBLE) in the capability registry.
4. **Deterministic formatters:** Implement pure SRT and WebVTT formatters. VTT is
   stored as a companion rendition on the same `CaptionAsset` and derived
   `AssetRecord` rather than a separate operation.
5. **Port and unavailable adapter:** Add `CaptionEnginePort` in `application/ports`
   and `UnavailableCaptionAdapter` which fails closed by raising a typed
   `CaptionProfileUnavailableError` (`caption_profile_unavailable`) whenever
   invoked on unconfigured installations (strict prohibition of silent fallback).
6. **Architecture gate:** Add `test_caption_substrate_boundary.py` to forbid
   imports of `torch`, `whisperx`, `pyannote`, and other heavy speech packages
   in the substrate.

**Verification:**
- `tests/architecture/test_caption_substrate_boundary.py` enforces zero heavy imports,
  pure pack boundaries, port separation, data-only manifest, and typed fail-closed errors.
- `tests/unit/test_caption_pack.py` covers byte-identical golden SRT and VTT outputs,
  Unicode/Persian/ZWNJ text preservation, multiline cues, character escaping,
  timestamp rollover (seconds, minutes, hours, >24h), Level A/B bus dispatch, and undo.

## 2026-09-21 — Nagar Wave 4b: Advanced SubStation Alpha (ASS), Persian/Arabic RTL, and Cognitive Memory

**Status:** Accepted and implemented by Agent C (`arena/01a0c36f-nexus-ai-agent`).

**Problem:** Wave 4a introduced simple SRT and WebVTT formatting, but complex video
typography, Persian/Arabic right-to-left layout, and word-by-word karaoke timing
require Advanced SubStation Alpha (ASS v4.00+). Additionally, LangGraph cognitive
memory writes were not persisted to `LongTermMemory`, and router intent classification
depended strictly on English keywords.

**Decision:**
1. **ASS v4.00+ and RTL Formatter:** Implement pure `format_ass` with microsecond-to-centisecond
   rollover (`H:MM:SS.cc`), bidirectional punctuation anchoring (`\u200F`), and `\N` newline handling.
2. **Pure Operations:** Register `caption.generate_ass_rtl` (Level B, REVERSIBLE),
   `caption.style_vazirmatn` (Level B, REVERSIBLE), and `caption.highlight_words` (Level A, IMMEDIATE)
   in `CapabilityRegistry`.
3. **Burn-in RenderIR Extension:** Extend `RenderIR` with optional `subtitle_path` in `creative/slideshow/ffmpeg.py`
   to build allow-listed `ass` and `subtitles` filtergraphs cleanly.
4. **Multilingual Intent Router:** Add Persian keyword normalization and tokenization in
   `orchestration/router.py` to route Persian user requests accurately across task, memory, and personas.
5. **Cognitive Memory Persistence:** Wire `LongTermMemory.store` into LangGraph's `_memory_writer`
   and wire `ToolRegistry` into `_executor_agent`.

**Verification:**
- 47 architecture boundary tests passed (`tests/architecture/`).
- 63 unit and integration tests passed (`test_caption_ass.py`, `test_caption_pack.py`, `test_router_multilingual.py`, `test_graph_memory.py`, `test_graph.py`, `test_router.py`, `test_persona_routing.py`).
- Pre-push coordination check passed with zero overlap against Agent A and Agent B leases.

## 2026-09-21 — P0 Week-1 security batch + feature-engine wiring (audit follow-through)

**Status:** Implemented on `arena/01a0c3a0-nexus-ai-agent`; pending review/merge.
**Problem:** The 2026-09-21 audit (`AUDIT_REPORT_2026-09-21.md`) found four
critical P0 gaps — bot auth consulted in only two of ~80 command paths
(P0-2), public PII on the dashboard API (P0-5), path traversal in
`/cloud` + `/download` (P0-6) and a duplicate shadowed `CommandHandler("start")`
that left the referral loop dead (P0-4) — plus 379 lines of "documented"
feature engines (`features/tools.py`, WordleFA, NumberGuess, QuickPoll) that
nothing imported (P0-1/P0-8).

**Decisions:**

1. **Global access guard as a conditional-check handler (P0-2).**
   `AccessGuardHandler` (PTB `BaseHandler`) is registered in group -1 and
   its `check_update` returns True *only for denied users*. PTB then runs
   the denial callback (rate-limited reply + structured audit log) and
   blocks the update; allowed users are invisible to the guard. This gives
   one choke point with zero per-command edits and no double-processing,
   while keeping the existing per-command checks (defense in depth).
   *Rejected alternatives:* wrapping every handler (unmaintainable); a
   `TypeHandler(Update)` that always claims (would also block allowed
   users, since blocking is decided by `check_update`, not the callback
   return value); middleware at the HTTP layer only (polling mode has no
   HTTP layer).
2. **AST-whitelist calculator instead of `eval` (P0-1).** The engine parses
   with `ast.parse(mode="eval")` and walks a closed node whitelist
   (numeric constants, the six arithmetic ops + pow/mod, whitelisted math
   functions/constants). Attribute access, subscripts, strings and
   containers are unrepresentable, which kills the classic
   `().__class__.__bases__[0].__subclasses__()` class of escapes outright;
   bounds on length (200), node count (128), depth (64), integer exponents
   (≤1000), factorial (0–170) and result magnitude stop `9**9**9`-style DoS.
   Persian/Arabic-Indic digits and `^`/`×`/`÷` are normalized.
   *Rejected alternatives:* `simpleeval`/`asteval` dependencies (new
   supply-chain surface for a 150-line stdlib module); keeping `eval` with
   a tighter regex (regex gates are the thing that failed the audit);
   keeping `%` as "÷100" (silently wrong for `100%20`; modulo is the
   calculator-correct semantics — documented as a behaviour change).
3. **One shared `FeatureEngines` container (P0-8).** Engines are built once
   in `_init_v2_engines`, stored in `bot_data["feature_engines"]`, and
   passed into `build_handlers` (optional kwarg; tests may omit it).
   Commands are closures from `build_feature_command_handlers` bound to
   that container. This fixes per-call engine construction (which dropped
   quiz/wordle/guess state between messages), the double `ReferralEngine`
   construction, and makes every command unit-testable without a bot.
   **Lazy bot binding:** the Telegram bot only exists at runtime, so
   bindable engines (`ReminderSystem.bind`, `ForceJoinManager.bind`,
   `AnonymousChatManager.bind`) are bound in `post_init` and defensively
   re-checked per use (`_ensure_bot`). *Rejected alternatives:* passing
   `application.bot` through `build_handlers` (build-time API does not
   have it, and would couple tests to a live bot); constructing engines
   inside each handler (the bug being fixed).
4. **Dashboard: PII-free responses + optional bearer gate + private bind
   (P0-5).** Responses are PII-free in *all* modes (only the internal
   surrogate id + join time). `NEXUS_DASHBOARD_TOKEN` enables a constant-time
   bearer check (401 fail-closed when set and wrong). When unset the API
   is open *by design* for local development, and `docker-compose.yml`
   binds 8000 to `127.0.0.1` so the default deployment cannot leak it.
   *Rejected alternative:* always-503 when no token is set (would break
   every existing local/CI consumer of `/api/dashboard/stats`); CORS-only
   (CORS does not stop `curl`).
5. **Path sanitization as a reusable helper (P0-6).** `bot/safe_paths.py`
   (`sanitize_file_name` = base-name-only + control-char/length checks;
   `safe_join` = suffix + `resolve()` + `is_relative_to`) is used by both
   `/cloud` (upload temp file, unique suffix against overwrite) and
   `/download` (DB name → safe local path). The raw command argument is
   never joined to a path; the unclosed file handle in the download
   fallback is fixed.

**Contracts:** new public settings `NEXUS_DASHBOARD_TOKEN`; new commands
`/guess`, `/cancel_remind`, `/reminds`; `/calc` `%` semantics change
(percent → modulo); unlisted users are now denied on all surfaces
(deployments must configure `NEXUS_ALLOWED_USER_IDS`/owner id); two new
files registered in `tests/architecture/legacy_baseline.json`
(`bot/access_guard.py`, `bot/feature_handlers.py` — bot-layer `telegram`
imports, same category as every existing `bot/*` file). No schema
migration: `Reminder.status` is a free-form string (`pending|sent|
cancelled|failed`).

**Evidence:** 108 new tests (behavioural + security payloads + DoS inputs);
881 passed / 20 PostgreSQL-only skips; `ruff check` + `ruff format --check`
clean; `mypy src` clean (197 files). The stale `P0-security-batch` lease
from the finished session `arena/01a0c316-nexus-ai-agent` (PR#30 merged as
`5e5009a`) was released with an explanatory board note and re-claimed by
this session per owner instruction; see `.agents/board.json`.

## 2026-09-21 — P0-7 LLM-egress consent gate + P1-2 event-loop non-blocking

**Status:** Implemented on `arena/01a0c3a0-nexus-ai-agent`; pending merge in PR#34.

### P0-7: AIMemory consent gate

**Problem.** The main message handler (`on_message`) created a fresh
`AIMemoryEngine()` per message and fire-and-forget'd
`update_from_message(user_id, text)` — sending *every* user's raw
message text to the external Gemini model with no consent, no opt-out,
no rate limit, and one new provider per message.

**Decisions:**

1. **Default-deny, consent tri-state.** `UserMemory.ai_memory_consent` is
   `str | None` (tri-state: `None` = unset, `"granted"`, `"denied"`).
   No egress unless exactly `"granted"`. Rejected: opt-out model
   (pre-existing users would egress without knowing), checkbox in
   /settings (too hidden for a privacy gate).

2. **One-time inline-keyboard question.** Shown exactly once per user
   (tracked via `ai_memory_prompted: bool | None`). Ignoring the question
   does not re-prompt (no prompt spam). Rejected: a persistent /consent
   command (would require users to know the command exists).

3. **Gate enforced inside the engine, not at call sites.** Returns an
   outcome string (`EGRESSED` / `SKIP_*`). No future caller can bypass
   the gate. `ensure_consent_prompted()` is a pure-orchestration helper
   (testable, in `memory_handlers.py`).

4. **New Alembic revision `7c2f9d41e8a3`.** Three nullable columns on
   `usermemory` (no server default → zero drift on `alembic check` on
   both SQLite and PostgreSQL). CI pinned from `f4a9c2e71b08` to
   `7c2f9d41e8a3`.

5. **Shared engine instance.** `FeatureEngines.ai_memory` is built once
   in `build_feature_engines` (single Gemini provider, single rate-limit
   dict). `/memory`, `/forget_me`, `on_message` and the consent callback
   all share it.

6. **`forget_user` = consent revoke.** The row is deleted (including
   `ai_memory_consent`), so any future egress requires a fresh vote.
   Rejected: soft-delete (complex, privacy-unfriendly).

**Tests.** 17 new tests in `test_ai_memory_consent.py` (engine gate,
global kill switch, one-time prompt, callback, rate limit, forget-wipes,
shared instance, schema + migration chain). 2 pre-existing tests in
`test_ai_memory.py` rewritten to the new contract with proper DB
isolation.

### P1-2: Event-loop non-blocking

**Problem.** All four sync-DB feature engines (`ReminderSystem`,
`ReferralEngine`, `ForceJoinManager`, `AnonymousChatManager`) executed
synchronous `Session(engine)` blocks inside `async` handler coroutines,
blocking the event loop on every message.

**Decisions:**

1. **`asyncio.to_thread(sync_core)` reference pattern.** Each public
   async method is a thin wrapper over a `*_sync` core. The task
   management (`_schedule`, `task.cancel()`) stays on the loop thread.
   Rejected: migrating to `AsyncSession` (too invasive for a batch
   change, touches every engine and its tests).

2. **Cached engines with `check_same_thread=False`.** `_sync_engine` is
   `@lru_cache`'d per `db_path` (or stored on `self`). Sessions are
   created and used within a single worker thread (safe), but the
   connection pool may be accessed from both the loop and worker threads
   (requires the flag).

3. **Call-site offload for owner commands.** `ForceJoinManager.set_config`
   / `get_config` (sync classmethod calls from `handlers.py`) wrapped at
   the call site with `asyncio.to_thread`. Same for referral
   `format_stats` / `format_leaderboard` / `process_referral` /
   `get_referral_link`.

**Tests.** All 990 existing tests pass (20 PG-only skips). The sync
methods are exercised through the existing behavioural tests which now
go through the async wrapper + `to_thread`.

**Evidence.** `make lint` ✅, `make types` ✅ (209 files), `make test` ✅
(990 passed, 20 skipped, 53.58s).

### Nagar Wave 8/9 — apply lane + local speech (agent F, task-104/105) + task-110 deferral

**Date:** 2026-09-21; implemented on `arena/01a0c460-nexus-ai-agent` (this session first mis-declared عامل E; corrected to F — E was taken twice already, see board `identity_map_note`).
**Status:** Accepted **and implemented** (PR: 104+105 only).

**Decision:**
1. **Apply lane (`nexus.apply.lane`, `creative/rendering/`):** typed `LaneOp` values → validated `LaneIR` → pure compiler (filtergraph + byte-exact argv, golden-pinned) → exactly one FFmpeg process (no shell, staging + atomic publish, probed evidence). Loudness is film-standard two-pass. 8 composable ops: trim/speed/reverse/freeze/xfade/title/loudnorm/duck.
2. **Local speech (`adapters/whisper_local.py`, `[speech]`/`[translate]` extras):** faster-whisper (CTranslate2, int8 CPU, no torch) behind `CaptionEnginePort`, lazy import, `to_thread`, offline-first (hub forced offline without explicit consent). Diarization v1 = energy-VAD anchors + the pack's pure merge-then-stamp. Three pure pack ops registered → **caption `pending=0`, pack activates**. The `[speech]`/`[translate]` extras are unique to this PR (PR#33 has none).
3. **task-110 DEFERRED to PR#33 (no code shipped):** this session also implemented OTIO interop + a sync conv-store, then discovered PR#33 (branch 3aa) had already delivered task-110 first, green, in review — its claim was invisible because it never reached `main` and this base predated it (split-brain). Per the overlapping-PRs rule the duplicate was fully reverted (branch history pre-reset preserved the work). Forensic finding kept for a post-merge supplement (wave-3 task-121): PR#33 keeps `include_markers` but ignores it (zero marker references in its ops) — markers (Marker.2 on the Stack) remain open. Conv-store: PR#33's aiosqlite adapter (15 tests) is the keeper.

**Verification:** `tests/unit/test_rendering_lane.py` (20: 16 golden + 4 real FFmpeg 7.0.2 encodes), `test_caption_engine_adapters.py` (13), `test_rendering_lane_boundary.py` (4); `ruff check` + `format --check` + `mypy` clean; pre-push `agent_board check` zero overlap vs agent B's active lease.

### D-0005 … D-0008 — color/exposure lane ownership decisions (wave 8, ADR-lite)

**Date:** 2026-09-21; implemented on `arena/01a0c58e-nexus-ai-agent`.
**Status:** Accepted **and implemented** (D-0005/D-0006/D-0008 are deferrals —
accepted as *not now*, with the trigger that reopens each one named).

**On the identifier family.** These use a new zero-padded `D-00NN` ADR series.
They are **not** the historical `D1–D10` Phase-D schema bundle in the numbering
table above, and `D-0007` is not `D7`. The log's own rule is that an identifier
is optional and only for traceability; the padding exists precisely so the two
families cannot be confused in a grep.

---

**D-0005 — No `SplitOp`: the lane stays one-input/one-output until a
multi-output encode exists.**

*Problem.* A colour/exposure lane makes fan-out tempting: grade once, emit a
proxy *and* a master from the same pass.
*Decision.* Deferred. `CompiledLane` exposes exactly one `video_out` and one
`audio_out`, `argv()` writes exactly one `-y` destination, and the executor runs
exactly one FFmpeg process with staging + atomic publish. A split would break
the single-encode invariant that makes the artifact's provenance auditable
(one process ⇒ one set of probed evidence ⇒ one journal entry).
*Rejected alternatives.* (a) FFmpeg's multi-output argv (`-map ... out1 -map ...
out2`) — one process but *two* artifacts, so the "one artifact per encode"
evidence model needs a redesign, not a flag; (b) two sequential encodes — doubles
decode cost and makes the two outputs non-identical by construction.
*Reopens when* a real consumer needs proxy+master atomically, and the executor
gains per-output probed evidence.

**D-0006 — `.nexus/continuum.json` is refreshed only in a release cut, not per
wave.**

*Problem.* This wave adds 178 test cases; the continuum's `test_count_expected`
is already stale on `main` at `649`.
*Decision.* Do not touch it here. Two independent reasons: (1) the file is under
another task's **exclusive-path lease** — board claim `task-135-lockstep-residue`
holds `["README.md", ".nexus/continuum.json"]`, and the coordination rule is that
an exclusive path is not touched by a second branch; (2) a per-wave counter is
guaranteed to churn into merge conflicts across parallel branches for zero
safety benefit, because nothing gates on it. It is refreshed deliberately at a
release cut (next: v3.14), together with `VERSION`/`pyproject`/`CHANGELOG`.
*Rejected alternative.* Bumping it in this PR — it would collide with PR#33's
diff on the same file and steal task-135's scope.
*Consequence, stated plainly.* `test_count_expected` remains wrong after this
wave. That is pre-existing drift with an owner, not new drift; task-135 stays
queued.

**D-0007 — The EV→`eq` gamma mapping, and the source of every colour bound.**

*Problem.* Three FFmpeg filters, three different notions of "out of range", and
the popular documentation disagrees with itself (`eq` contrast is quoted as
`-2.0…2.0` in some places and `-1000.0…1000.0` in others).
*Decision.* Take the bounds from the filter **sources**, and clamp in the IR:

| Fact | Source (FFmpeg `master`) |
|---|---|
| gamma clipped to `[0.1, 10.0]`, contrast to `[-1000.0, 1000.0]`, brightness `[-1,1]`, saturation `[0,3]`, `gamma_weight` `[0,1]` | `libavfilter/vf_eq.c` — `set_gamma` / `set_contrast` / `set_brightness` / `set_saturation` all use `av_clipf` |
| `eq`'s LUT is `v → v ** (1/gamma)`, hence `gamma = 2**EV` brightens on positive EV | `vf_eq.c` `create_lut` (`double g = 1.0 / param->gamma`) |
| `eq` is a *true* no-op at neutral | `vf_eq.c` `check_values` → `param->adjust = NULL` when contrast 1.0, brightness 0.0, gamma 1.0 |
| `eq` takes the non-LUT fast path only while `\|contrast\| < 7.9` | `vf_eq.c` `check_values` |
| `temperature` = `{.dbl=6500}, 1000, 40000` | `libavfilter/vf_colortemperature.c` `colortemperature_options[]` |
| `kelvin2rgb(6500)` ≈ `(1.000, 0.997, 0.981)` — **not** an exact identity | `vf_colortemperature.c` `kelvin2rgb` |
| `eq` accepts planar YUV/gray only; `colortemperature`/`colorbalance` accept RGB only (disjoint sets) | `vf_eq.c` `pixel_fmts_eq[]` vs `vf_colortemperature.c` `pixel_fmts[]` / `vf_colorbalance.c` `pix_fmts[]` |
| `gm` = "set green midtones", `{.dbl=0}, -1, 1`, **added** to green | `libavfilter/vf_colorbalance.c` `colorbalance_options[]` + `get_component` |

*Consequences adopted.* `gamma = clamp(2**EV, 0.1, 10.0)` clamped in Python, so
the argv never claims a grade FFmpeg would have silently clipped; the unclamped
band is therefore ±log2(10) ≈ ±3.32 EV and both ends are pinned as golden
contracts. `tint/50 → gm`, positive = green. `6500 K` is neutral because it is
the filter's own default, and the RGB stages are elided there because they do
*not* short-circuit. The disjoint pixel-format sets are the reason for the single
`yuv420p → rgb24 → yuv420p` round trip, shared by both RGB filters.
*Rejected alternatives.* Reading the bounds from prose docs (they conflict);
letting FFmpeg clip (the argv would lie); `eq=brightness` instead of gamma
(brightness is a linear offset that clips highlights, gamma is the curve that
matches a stop).

**D-0008 — No filmic tone-mapping (`tonemap=hable`) in this lane.**

*Problem.* Once an exposure op exists, the obvious next step is a filmic
highlight roll-off; `hable` is the well-known style.
*Decision.* Not now. `tonemap` requires linear-light float input, which means a
`zscale` transfer-primaries/matrix chain and a working knowledge of the source's
tagged colour space. Guessing the input transfer function is worse than not
tone-mapping: it silently re-grades every clip differently depending on its
metadata. The lane currently guarantees a *predictable* transform.
*Rejected alternatives.* (a) `tonemap=hable` on assumed BT.709 input — mislabels
any HLG/PQ source; (b) `eq` with `gamma_weight < 1.0` as a cheap highlight
protect — plausible, but it changes the meaning of the EV mapping in D-0007 and
needs its own photometric contract.
*Reopens when* the lane can read the source's colour metadata via `ffprobe`
(already the executor's evidence path) and pin it in the IR, so the transfer
function is a recorded input rather than an assumption.

---

**Verification (this wave).** New: `tests/unit/test_rendering_lane_exposure.py`
(16 golden pins) and `tests/unit/test_lane_duration_algebra.py` (162 cases:
40 seeded lanes × 4 invariants + 2 structural guards). Both files were
mutation-checked — six deliberate breaks of the mapping/elision/guards and four
breaks of the duration algebra each turned the suite red, and a new op added to
the `LaneOp` union is caught by the restatement-vocabulary guard. Runbook:
`docs/ops/COLOR_LANE.md`. Full suite on this branch: **1359 passed, 20 skipped**
against a measured base-commit baseline of **1181 passed, 20 skipped** — +178
cases, no new skips, no regressions. `ruff check .` → 0 errors;
`ruff format --check .` → no files to reformat; `mypy src` → clean, 221 source
files. The exact invocations are in §3 of that runbook.

---

## 2026-09-22 — dead engines behind live handlers: wire through `bot/surface` (D-0009)

**Status:** Accepted and implemented on `arena/01a0cb38-nexus-ai-agent` (PR#54).
**Evidence:** `docs/audits/DEAD_ENGINES_2026-09-22.md`.

**D-0009 — Wiring a dead engine goes through the framework-free surface, and the surface owns
the authorisation the engine never had.**

*Problem.* `features/ads.py` (242 lines, ten methods), `features/channel_manager.py` (239 lines)
and `features/onboarding.py` (122 lines) had **no importer anywhere in `src/`** — verified by
`grep -rn` over `src/ tests/ scripts/ migrations/` — while `bot/handlers.py` answered thirteen
commands with constants (`"(simulated)"`, `"Ad campaign created successfully."`, `"Onboarding step
completed!"`). Two properties make this a design decision rather than a bug fix: (a) the fake
replies *cannot* be distinguished from working code by reading the handler list alone, and (b) the
engines' write APIs are id-only (`AdManager.pause_campaign(campaign_id)`), so a naive wiring turns
a dead module into a cross-chat IDOR.

*Decision.* Add one module per engine under `bot/surface/` and change nothing but imports in
`handlers.py`; keep every engine call behind `asyncio.to_thread`; put the chat-scope authorisation
in the surface (`_load_owned`); render only fields the schema stores; and let
`tests/unit/test_surface_registration.py` act as the ratchet — its `EXPECTED` map (now 20 commands
plus a callback-pattern map) and its forbidden-string list make a stub re-introduction a test
failure rather than a code-review miss. `features/onboarding.py`, `worker.py`, `bot/app.py` and
`README.md` were left untouched because PR#33 is actively editing them.

*Rejected alternatives.* (1) inline calls in `handlers.py` — adds ~200 lines to the highest-conflict
file and is only testable through `build_handlers`, which needs PTB; (2) extending
`bot/feature_handlers.py` — inside PR#33's diff and inside the unfixed `P0-8` double-construction
problem, so a "one owner per engine" claim could not have been made truthfully; (3) DI-first (single
`bot_data` engine registry) — correct, but it pre-empts `task-124`/`P0-8`; the accepted shape is a
step toward it (`manager_for` memoises into `application.bot_data`); (4) truth-only deletion of the
stubs with a "not wired in this build" reply — honest, but it removes thirteen working commands to
fix a lie that real code could have fixed. The full comparison table, with the collision measurements,
is §3 of the audit.

*Consequences.* Two facts are now guaranteed by tests rather than by intent: a `bot/surface` module
that needs a PTB-coupled engine must import it lazily (R12 in `docs/architecture/MODULE_MAP.md`,
enforced by `test_surface_onboarding.py::test_the_surface_package_imports_without_telegram`), and an
engine mutation reachable from a command must carry an ownership check (T14 in
`docs/architecture/SECURITY.md`). Known residuals — no ad-delivery tick yet, `/start` still not
onboarding first-time users, owner-only moderation instead of admin-aware — are enumerated in §6 of
the audit and queued as `task-159`, not left implicit.

*Reopens when* `P0-8` lands a single engine registry: at that point `manager_for` and the ad/channel
read paths should move onto it, and D-0009's surface-owns-authorisation rule should be re-examined
for whether the check belongs one layer down, in the engine, where a second caller (the delivery
tick) would otherwise have to duplicate it.

## 2026-09-24 — P0 stabilization day: legacy creative HTTP lane, studio surface wiring, verifiable backups (D-0010 … D-0012)

**Status:** Accepted and implemented on `arena/01a0d23e-nexus-ai-agent` (board claims
`task-165` / `task-166` / `task-167`, zone `p0-stabilization`).
**Evidence:** `docs/audits/P0_STABILIZATION_2026-09-24.md` (repro scripts, before/after
transcripts, merge-file measurements). Owner directive of 2026-09-24 (Persian, three P0s).

### D-0010 — Legacy `/creative/*` HTTP lane: keep+harden (strictly harden-edged) → deprecate → remove

*Problem.* `api/app.py` carries a pre-Nagar pipeline — `POST /creative/video-edit` +
`GET /creative/jobs/{job_id}` writing into `creative/job_registry.py`’s own registry,
driving `creative/video_director.py` + `creative/ffmpeg_executor.py` directly — beside the
canonical Capability/Command/Job chain. On the audited baseline the GET answered **200 to
any unsigned caller with full job data** (local paths, source URLs), uploads had no byte
cap, and the downloader followed redirects with no SSRF guard (open PR#58 owns the SSRF
fix). Two hardened parallel creative pipelines is exactly the architectural duplication
the owner forbade.

*Decision.* One canonical creative execution path: the studio chain
(`creative_surface → JobQueuePort → worker → packs registry → CommandBus → lane →
measured artifact → translated notify`). The legacy lane survives only as a
keep+hardened, deprecated, contract-frozen edge — strictly to not collide with the
in-flight SSRF repair (PR#58) and not to orphan the job-format consumers that CHANGELOG
v3.0 recorded as live — on a deprecation track whose removal task lands after PR#58
merges. Hardening shipped now: the GET runs the same fail-closed HMAC gate as the POST
(503 without `NEXUS_API_HMAC_KEY`, 401 unsigned/stale/wrong; no new auth stack), multipart
uploads over `_MAX_UPLOAD_BYTES` (500 MiB) die 413 before a job row exists with partial
temp files unlinked, and both routes are `deprecated = True` in OpenAPI.
An architecture ratchet freezes the `/creative` route set, whitelists every importer of
the three legacy modules, and requires both handlers to call the gate — so the legacy
surface can only shrink from here. GET HMAC signs `"{timestamp}:"+b""` (empty body).

*Rejected alternatives.* (1) *Immediate removal* — would orphan the in-flight PR#58 SSRF
repair and the signed consumers the v3.0 changelog documents; removal is sequenced, not
abandoned. (2) *Migrate into packs* — the legacy lane's Gemini-Vertex freedom is
incompatible with the typed-operation command bus; migration without a typed-op
substitute is a rewrite, not a stabilization. (3) *Leave as-is with a docs warning* —
the unsigned-GET data exposure is a live vulnerability, not a documentation issue.

*Reopens when* PR#58 merges: removal PR (routes + three legacy modules + registry),
evidence = ratchet suite + zero callers in `grep` + a release note.

### D-0011 — `/edit` `/caption` `/grade`: the only Telegram face of the canonical chain

*Problem.* On the audited baseline the studio surface was dead and lying: the handlers
were never registered in `bot/app.py`, the worker had no `creative_render` handler, the
command map leaked a bogus `mapper` key, idempotency used `uuid4()` (Telegram redelivery
= duplicate jobs), users saw raw `creative.not_replied`-style keys, and queued /
completion flows had no translations (`creative.*` absent from all 15 locale files).

*Decision.* One one-shot surface, one chain. The surface validates via the pure mapper,
stages the replied media into a deterministic job workspace
(`creative_<sha256(idempotency)[:12]>`), enqueues `creative_render` with an idempotency
key anchored to the Telegram message id (`creative:{user}:{chat}:{message}` — redelivery
dedupes at the durable UNIQUE key), and speaks only i18n catalog strings (16 new
`creative.*` keys × 15 locales; parity-gate enforced). The worker
(`creative/render_jobs.py`) treats the queue row as an untrusted trust boundary
(workspace containment under `creative_temp_dir`, input inside workspace, extra keys
forbidden), dispatches the canonical op through `build_runtime_registry` +
`CommandBus` with the same idempotency key, renders with the allow-listed FFmpeg, and
returns measured facts (probe + sha256). Execution honesty: the op matrix is exactly
what exists — `edit trim|speed|reverse`, `grade exposure|proxy|otio`,
`caption transcribe` — while `lut` (no shipped `.cube` assets / no lane LUT op) and
`burnin` (no subtitles instrument in the lane IR) are **refused typed at the surface**,
never accepted and faked; caption chains fail closed typed (`caption_profile_unavailable`)
when the `[speech]` engine is absent, mirroring the §7 rule of CREATIVE_STUDIO.md.
The OTIO and caption→SRT branches deliver real document artifacts. Completion notify
(translated, typed failures, workspace ownership + cleanup) lives in the grandfathered
`bot/app.py` since the frozen import-boundary bars telegram from new modules.

*Rejected alternatives.* (1) touch `bot/handlers.py` — task-106's original constraint,
kept; the registration is one dedicated block in `build_application`. (2) Ship
`lut`/`burnin` as stubs — explicitly forbidden by the anti-silent-degradation rule.
(3) A new notify module outside the grandfathered set — violates the frozen
import-boundary ratchet.

*Reopens when* a lane LUT/subtitles instrument or shipped LUT assets exist — at that
point the two refused ops re-enter the matrix with their own regression tests.

### D-0012 — Backup "success" must be measured and round-trip-verified, never asserted

*Problem.* `maintenance/backup.py` returned `uploaded=True` the moment the upload call
returned: a corrupt, truncated or wrong-key artifact in R2 was indistinguishable from a
healthy backup, and the summary carried no timestamp, so "nightly backups exist" was an
unverifiable sentence while the scheduled workflow's failures were invisible to the
success path. Separately, `sqlite3.backup()` against a 0-byte or corrupt source silently
yields a valid-looking but empty dump (measured: 4096-byte header-only artifact) — a
perfect false-success masquerade.

*Decision.* The success contract is now: artifact exists AND non-empty AND sha256-measured
AND locally verified (SQLite: restore into an isolated temp DB → `PRAGMA integrity_check`
= `ok` AND non-trivial user-table inventory; PostgreSQL: pg_dump completion footer +
non-empty — restore-into-cluster needs a live target the job has none of, recorded as the
typed limitation) AND round-trip-verified after upload (re-download remote bytes, must be
byte-identical) — else the run hard-fails (non-zero exit, never mislabeled). Success ⇒
summary + structured log carry `sha256` / `size_bytes` / `verified` / `timestamp`.
No new backup tooling was imposed: engine selection (`pg_dump` for
`NEXUS_DATABASE_URL`, sqlite online-backup otherwise) and the R2 provider chain were
kept from the repo; `R2Provider.download` already existed, so no `storage/` change was
needed. Residual (owner-side, task-164): repository secrets for R2 must be configured
before a real dispatch can prove end-to-end truth in Actions — with validity of the
pipeline now test-covered, the remaining failure would be loud and typed.

*Rejected alternatives.* (1) rclone/sqlite3 CLI/rsync tooling — rejected *after* reading
the engine: the repo's own dump primitives and provider already expose download, so new
dependencies would solve a problem the repo had already solved. (2) Treating a
successful `upload()` return as proof — that was the reported bug.

## 2026-09-24 — D-0013: one canonical Nagar command + capability contract (Gate 2 reconciliation)

**Status:** Accepted on branch `arena/01a0d43c-nexus-ai-agent` (board task-179);
contract page
[`architecture/COMMAND_CAPABILITY_CONTRACT.md`](architecture/COMMAND_CAPABILITY_CONTRACT.md),
governance record
[`architecture/adr/0005-canonical-command-capability-contract.md`](architecture/adr/0005-canonical-command-capability-contract.md);
tests and CI evidence are recorded separately on the contract page.

*Problem.* Two Gate 2 reports claimed incompatible canonical contracts
(`schema_version = 2` with external id `nagar.command.v1` and a wired bus vs a
parallel `Command Envelope v2` with canonical `nagar.command.v2`, a new
package, and ADR 0005–0008), and the existing `CommandBus` returned cached
results before checking actor, project, capability, schema, references, or
payload. Neither report could be accepted without reconciliation against the
live repository.

*Decision.* Keep `nagar.command.v1` as the external protocol identifier, the
existing `TypedCommand`, registry, reference resolver, pack handlers, and pure
handler boundary. Evolve the envelope with schema `1|2` (legacy shape vs
explicit actor/project/provenance claims), inject a trusted project authorizer
at composition, and derive schema/version/permissions from the installed
registry, never from client snapshots. Canonical order: parse → envelope +
operation schema → actor/project grant → capability/version/permissions →
execution policy (mode + A/B/C/D) → project-scoped references → idempotency
reservation (project, operation, key) with fingerprint conflict → revision
preconditions on new work → pure handler and atomic commit. Same key +
different payload is a deterministic `IdempotencyConflictError`; claim-less
schema-1 commands without an authorizer keep dispatching under deprecated
implicit local trust so the runtime-owned call sites work unchanged. No
second bus, no second resolver, no parallel envelope package, no protocol
rename, no database migration. The `v2` protocol id is refused at parse and
banned from `src/` by guard.

*Limits.* The bus reservation is per-bus in-memory: no cross-process,
cross-instance, or post-restart claim. The durable SQLite queue still returns
the original job id for a reused key without comparing payloads (lifecycle
follow-up, board task-182). A project asset record is logical membership, not
physical file existence. Explicit service grants at the three runtime call
sites are the runtime owner's follow-up (board task-181); until then the
implicit local path cannot be retired. Integration with PR#67's
`required_packs`/lifecycle bus gate is NOT VERIFIED (board task-183; seam at
stage 4). The `preview` execution mode is reserved surface without an
implementation.

*Rejected alternatives.* (B) Agent 2's parallel v2 envelope (no bus
integration, duplicated models, hardcoded operation snapshot, gate
weakening, no PR); (C) a minimal additive change with unenforced
authorization; (D) a full `v2` protocol cutover across manifests and logs;
(A′) PR#68 verbatim (required claims breaking runtime-owned call sites).
Scored in ADR 0005; salvageable Agent-2 ideas (advisory snapshots,
fail-closed locality, preview surface, the matrix question) folded into this
contract, and PR#68's queue hardening plus runtime call-site migrations stay
valid follow-ups for their lanes.

*Reopens when* an authenticated multi-user project store, a durable
cross-process reservation adapter, or the PR#67 lifecycle integration lands;
publish a versioned migration plan and exercise redelivery/crash recovery
before claiming exactly-once or production-grade durability.

### D-0013 amendment (task-183): lifecycle seam integrated at stage 4b

The *Limits* line above ("Integration with PR#67's `required_packs`/lifecycle
bus gate is NOT VERIFIED … seam at stage 4") is superseded. PR#67's
`creative/studio/lifecycle.py` is consumed byte-identical (`9c3a34f`) and
called exactly once, at sub-stage **4b**: after the actor/project grant and
capability permissions, before execution policy, reference validation, the
idempotency reservation, preconditions and the handler. Refusals: unknown,
`STUB`, `RETIRED`, and `EXPERIMENTAL` without the opt-in.

*Trust boundary.* The opt-in is composition-root state
(`CommandBus(..., allow_experimental=...)`), never an envelope field and
never a queue-row field. The render worker, the only production site that
sets it, derives it from the canonical operation via
`render_jobs.EXPERIMENTAL_OPT_IN_OPERATIONS`, which is pinned to exactly the
surface operations on an `EXPERIMENTAL` pack. An earlier revision carried it
as `CreativeRenderPayload.allow_experimental`. That let whoever wrote the queue
row choose lifecycle policy, so it was replaced before merge.

*Merge with PR#67.* The merge is semantic, not just textual. Keep stage 4b,
drop PR#67's stage-3.5 call and its payload/surface flag, and add
`color.apply_lut` to the opt-in set. The architecture guards and the
opt-in-completeness test go red on any other resolution.

*Evidence.* `tests/unit/test_gate2_lifecycle_seam.py`,
`tests/unit/test_gate2_lifecycle_mutations.py`,
`tests/unit/test_capability_lifecycle.py`,
`tests/architecture/test_lifecycle_gate_boundary.py`, and the task-183
trust-boundary tests in `tests/unit/test_creative_render_jobs.py`.
## 2026-09-24 — Security-boundary truth salvage: PR#58 evidence reconciled onto current main (D-0015)

*Problem.* PR#58 ("Security Boundary hardening — S1–S5") was drafted against base
`a997aab` and left in DRAFT/CONFLICTING state while main advanced to `035a896`.
Its claims were never re-verified: on current main, (S1) the access guard raised
no `ApplicationHandlerStop` — and worse, its `check_update` was `async def` while
PTB v21/v22 call `check_update` synchronously, so the dispatcher saw a truthy
coroutine for **every** update: the allow-list was never consulted, authorized
users received denial UX, and denied users' commands still executed in group 0;
(S2) `_is_enabled_anywhere_sync` used the Python identity comparison
`ForceJoinConfig.enabled is True`, which compiles to `WHERE 0 = 1` — the
force-join gate could never block anyone — and `check_membership` failed **open**
when the bot was unbound, while the startup `post_init` binds inside a broad
`try/except` that can swallow a bind failure (no machine guarantee bind precedes
traffic); (S3) both redaction pipelines missed the `api.telegram.org/bot<token>`
URL form, bare `?key=`/`&key=` query secrets, and (stdlib/structlog pipeline)
URL userinfo, and `redact_fields` never considered the *key* a value sat under;
(S4) four Gemini call sites still sent the API key as `?key=` in the URL; (S5)
`_download_video_to_temp` fetched the attacker-controlled `video_url` with a raw
`httpx.AsyncClient(follow_redirects=True)` and no validation or safe transport —
and `SafeAsyncTransport` itself passed the raw httpcore response stream into
`httpx.Response`, so any *successful* fetch would have crashed on httpx 0.28's
`isinstance(response.stream, AsyncByteStream)` assert (unseen because every
existing test blocked before a response existed).

*Decision.* Recover only the real delta, on a fresh branch from current main,
with every fix proven at the level where it fails: S1 — sync `check_update` per
the `BaseHandler` contract **and** `ApplicationHandlerStop` on every denial path
(silent-drop, callback, message), all proven through the real
`Application.process_update` group loop (a fake network boundary only — a
replica loop like PR#58's would have masked the async-`check_update` defect,
and PR#58's STOP-only fix would have bricked the bot for every user including
the owner); S2 — `col(ForceJoinConfig.enabled).is_(True)` (SQL `IS true` /
`IS 1`), and the unbound gate fails **closed** (non-member, uncached) because
no machine guarantee of bind-before-traffic exists; S3 — redaction widened at
the *logging boundary* in both pipelines (bot-URL tokens, `?key=`/`?token=`,
`x-goog-api-key` incl. quoted dict-reprs, userinfo stripping, secret-ish keys
replaced wholesale in `redact_fields`, nested-structure recursion in the
structlog processor), asserted against captured rendered log output;
S4 — all four call sites moved to the `x-goog-api-key` header (matching the
image-gen adapter, the existing in-repo reference implementation), locked by a
source-scan inventory test; S5 — fail-fast `validate_url` at job creation (400
before a job row) plus `SafeAsyncTransport` for the fetch (every connection
incl. redirect hops re-resolved, re-checked, IP-pinned), temp-file cleanup
asserted on refusal, and the transport stream wrapped exactly like httpx's own
default transport. PR#58 remains unmerged as evidence; nothing was blind-merged.

*Rejected alternatives.* (1) *Merge/update PR#58* — its base is 34 commits
behind, it conflicts, and its S1 test harness reimplements the dispatcher loop
(`await handler.check_update(...)`) in a way that would stay green while the
real dispatcher fails; updating it would inherit that proof debt. (2) *STOP-only
fix as in PR#58* — with the async `check_update` still present it turns the
fail-open bug into a full self-DoS (every user, including the owner, denied
and stopped). (3) *Port PR#58's `is_public_ip` IPv4-mapped recursion* — both
supported Pythons (3.11 sandbox / 3.12 CI) already block every mapped-private
form (over-blocking `::ffff:8.8.8.8` on 3.11 is fail-closed, not a hole);
not rebuilt. (4) *Fail-open-unbound + documented bind order* — documentation is
not a machine guarantee; the broad startup `try/except` stands.

*Evidence.* 9/9 mutation matrix (mutant → RED → restore → GREEN) recorded in
the PR; full gates `pytest -q` (1973 passed, 20 skipped — all
requires-PostgreSQL, pre-existing), `pytest -q -m "not slow"`, `ruff check .`,
`ruff format --check .`, `mypy src` clean; board claim
`sec-boundary-salvage-01a0d4c7` (zone `security-boundary`) with no overlap
against PR#67/#70/#71/#72/#73/#74; task-165's delivered-but-unreleased lease
stewardship-released per the PR#47 precedent with `gh` merge evidence.

*Supersedes the PR#58 gating in* D-0010: the SSRF hardening that decision
sequenced "after PR#58" is delivered by this decision's branch; the legacy-lane
removal ratchet ("reopens when PR#58 merges") now reopens on the merge of the
salvage PR instead.


## 2026-09-24 — S3/S5 adversarial closure of the security-boundary salvage (D-0016)

*Problem.* An independent adversarial pass over PR#76's S3/S5 surfaces (rule:
no evidence is accepted from the previous agent's report alone; every defect
needs source trace + minimal reproducer + observable bad behavior) proved five
real defects in the salvage's boundary code that its tests did not reach:

(S3-1) stdlib `exc_info` tracebacks are rendered by `Formatter.format` *after*
handler filters run, so an exception message carrying a secret reached the
final log raw — contradicting the module docstring's "exception tracebacks
… masked" claim (reproduced: `logger.exception` with a bot-token URL leaked
the raw token into the captured root-handler output);
(S3-2) `SecretRedactionFilter` assumed `record.args` is a tuple of strings,
but stdlib also documents a single *mapping* (`logger.warning("%(password)s",
{...})`): the filter iterated the dict's keys, destroying the record with
`TypeError: format requires a mapping` (rendered as logging-error spam, record
lost) or silently corrupting `%s`-dict args into their first key; non-string
args (`dict`/`list`/object `repr()`) rendered their secrets after the filter
entirely;
(S3-3) no rule covered `Basic <base64-credentials>` (RFC 7617) unless an
`authorization:`-style key prefix happened to be present — reproduced leaking
through logger args, exception messages, and the `handleError` replay on
stderr;
(S5-1) CGNAT `100.64.0.0/10` was absent from the guard's explicit blocked
list and `ipaddress`' `is_private` does not cover it on all supported runtimes
— `validate_url("https://100.64.0.1/")` and the Alibaba metadata address
`100.100.100.100` passed preflight;
(S5-2) the https-only rule lived only in the preflight `validate_url`: with
`follow_redirects=True`, a 302 `https→http` was followed and a *second,
plaintext* connection established and its body consumed (reproduced against
the scripted transport: `connects == [public:443, public:80]`, downgrade body
returned).

*Decision.* Close all five at the same boundary the salvage chose, without
weakening any existing assertion: S3 — the stdlib filter now normalises every
lazy-rendering surface (mapping args keep their mapping type with key-aware
wholesale redaction, other args are walked through the recursive redactor,
`exc_info` is pre-rendered through stdlib's own formatter and stored redacted
as `exc_text`, `stack_info` likewise), and `RedactingFormatter` wraps each
handler's formatter as a final rendered-line boundary (format/datefmt/style
preserved) — with the key/value rule extended to single-quoted dict-repr keys
(`'password': 'x'`) so object-repr leaks of fresh credentials are masked;
`Basic <token>` is redacted only when credential-shaped (≥14 chars of the
base64 alphabet, mixed case, digit or `=` padding) so prose like "basic
settings here" is untouched. S5 — `100.64.0.0/10` joins the explicit blocked
networks, and the https-only scheme is enforced inside
`SafeAsyncTransport.handle_async_request` on *every* request including every
redirect hop; malformed hosts httpx refuses to parse (octal IPv4) now surface
as `SSRFBlockError` so the route's 400 contract holds fail-closed.

*Rejected alternatives.* (1) *Redact only at the final formatter* — cannot
repair a record the mapping corruption has already destroyed; the filter layer
is required. (2) *Redact only at the filter* — cannot rewrite opaque object
reprs rendered lazily; the formatter layer is required. The layers are
complementary by construction (mutation S3-M12: removing both turns the
traceback tests red; removing either alone is caught by the other). (3)
*Blanket `str()` of unknown args* — would break `%d`/`%r` positional
semantics; rejected as non-backward-compatible. (4) *Broaden `Basic` to any
token after the word* — over-redacts prose ("Basic Authentication flow");
the credential-shape heuristic is the minimal fail-closed form. (5) *Block
the http redirect hop inside httpx's redirect machinery* — that would patch
httpx behavior instead of the transport boundary every request already
passes through.

*Evidence.* Independent reproducers (real root-handler capture, real loopback
TCP server, scripted-transport multi-hop) — all red at PR#76 head
`5b17a709`, all green after the fix; 12/12 mutation matrix (mutant → RED →
restore → GREEN) incl. per-layer and combined mutants; full gates at the
closure head: `pytest -q -m "not slow"` 1989 passed / 20 skipped (all
requires-PostgreSQL, pre-existing), `ruff check .`, `ruff format --check .`,
`mypy src` clean; real-runtime proofs: loopback refused with 0 server hits,
same-host DNS rebinding (preflight public → connect-time private) refused at
connect with 0 connects, real public fetch through `SafeAsyncTransport`
succeeds (backward compatibility).

*Amends* D-0015's evidence claim: T8's "asserted on captured rendered log
output" now additionally covers mapping/non-string args, tracebacks and the
`Basic` scheme; T9's "every connection incl. redirect hops" now additionally
covers scheme (https-only) and CGNAT. PR#76's claim
`sec-boundary-salvage-01a0d4c7` is continued by the closure session branch
(recorded on the board) — same zone, one owner.

### D-0017 — Job success is a verified state, not a handler's word (canonical job lifecycle)

> **ID note (release integration 2026-09-25).** This chain was drafted as
> `D-0017`/`D-0018`/`D-0019`/`D-0020` on the PR#78→PR#81 line, but `D-0017`, `D-0019`
> and `D-0020` were already owned on main when this branch merged (`D-0017` = Gate 2
> command contract, PR#72; `D-0019` = security-boundary salvage, `D-0020` = S3/S5
> closure, PR#79). To keep every citation unambiguous the whole chain moved to
> `D-0017`/`D-0018`/`D-0019`/`D-0020` at integration — job-lifecycle `D-0013`→`D-0017`,
> verification closure `D-0014`→`D-0018`, typed-failure `D-0015`→`D-0019`,
> execution-fencing `D-0016`→`D-0020`. `JOB_LIFECYCLE.md`, the Gate 5 audits and the
> board cite the new identifiers. The pre-merge `D-0017`/`D-0019`/`D-0020` readings of
> these sections are RETRACTED as identifiers (section content unchanged).

*Problem.* The queue completed a job the moment its handler returned a dict: a handler that claimed
`{"success": true}` with a zero-byte, truncated, stale or wrong-path artifact ended `COMPLETED`, and
nothing in the job layer ever re-measured the claim (A-side reproduced: `test_ab_...` completes a
zero-byte claim when the verifier registry is opted out). The worker adapter also deleted its
destination before re-rendering (`out_path.unlink()` + `overwrite=True`), so a failed retry destroyed
the previous bytes, and document artifacts (`.srt`/`.otio`) were written non-atomically — a crash
mid-write left a half file under the final name. Execution success and job success were conflated.

*Decision.* The canonical chain Command → Job → Runtime Execution → Artifact Verification → Result is
now explicit and enforced. `JobStatus` gains `VERIFYING` (persisted values otherwise unchanged — no
reasonless rename; canonical aliases `RUNNING≡PROCESSING`, `SUCCEEDED≡COMPLETED` documented in
`jobs/lifecycle`). The queue owns an independent verification phase for `creative_render` (default
registry, injectable): exists → size > 0 → expected path per operation → workspace containment →
sha256 recompute → probe evidence for media (the runtime's own allow-listed-binary probe) →
structural checks for documents; success requires execution success AND verification success;
anything else is terminal `failed` with `verification_failed:<code>` — including a crashing verifier
(fail-closed). Every transition is a guarded, status-conditioned UPDATE with owner+invariant
(`jobs/lifecycle.TRANSITIONS`); terminal states have no outgoing edges. Idempotency keeps
first-payload-wins with a structured conflict log; `attempt` counts executions; `get_result_chain`
assembles the Result (command/job/project/operation ids, attempt, statuses, three identities, sha,
size, probe, failure reason). The worker no longer deletes-then-renders (atomic rename replaces only
its own key-scoped previous attempt) and writes documents atomically. Runtime ownership untouched:
`creative/rendering/*`, `creative/packs/*`, `creative/studio/*`, `creative/slideshow/ffmpeg.py` are
zero-diff; the runtime's own probe/sha256 functions are the evidence source.

*Rejected alternatives.* (1) Verifier inside the handler — self-attestation, the exact
"verification uses the write response" anti-pattern. (2) A separate verification worker/queue —
over-engineered for an in-process SQLite monolith (no broker by architecture). (3) Renaming
`PROCESSING/COMPLETED` to `RUNNING/SUCCEEDED` in the persisted enum — a compatibility break with no
behavioral gain; aliases carry the canonical vocabulary instead. (4) Raising on same-key/different-
payload enqueue — would break the redelivery-collapse contract the Telegram surface depends on;
first-payload-wins + conflict log is deterministic and observable.

*Evidence.* `tests/integration/test_job_lifecycle_queue.py` (M1–M10, M10b, A/B, VERIFYING
observability, recovery, attempt accounting, §17 invariant on the real FFmpeg chain) and
`tests/unit/test_job_lifecycle.py` (transition matrix, invariants, claim dialects). Contract doc:
`docs/architecture/JOB_LIFECYCLE.md`.

---

## 2026-09-24 — Verification closure on the task-178 contract: every job type verified, gaps recorded honestly (D-0018)

### D-0018 — Gap closure rides the existing registry; verification dialects are per-artifact, never generalized guesses

*Problem.* PR#71 (task-178) proved the canonical lifecycle but shipped the built-in verifier
registry with only `creative_render`; its own board note listed the handoff GAPs: `slideshow_render`
had no verifier (a lying/truncated/zero-byte master completed the job), and the legacy `/creative`
HTTP lane can persist `done` with no artifact measurement. `pdf_extract` completed on a
`{"message": …}` result with no measurable artifact at all, and `story` returned a bare
`output_path` with no digest to cross-check.

*Decision.* Close the gaps **on** the task-178 contract — additive registration through the
existing `register_artifact_verifier` extension point, no lifecycle redesign (VERIFYING,
transition naming, `render_jobs.py`, runtime engine all untouched; this branch fast-forwards onto
PR#71's head so its commits are preserved). Each job type gets a verifier matching its **real**
artifact, measured from the tree: `slideshow_render` → the workspace-contained master `.mp4` at the
dispatched path (runtime probe); `story` → the Pillow-rendered PNG (Pillow structural decode);
`pdf_extract` → the extracted text layer, now persisted atomically at the payload-derived
`<stem>.extracted.txt` (whole-file UTF-8 decode). The RAG ingestion behind `pdf_extract` is an
external side effect and is deliberately NOT claimed as verified (absent independent evidence ⇒
not "done"). Consequence accepted: an empty text layer now FAILS (`empty_artifact`) instead of
reporting success — a removed false success. The legacy HTTP lane is NOT touched: it stays
frozen+deprecated (D-0010) and GAP-D is recorded with owner, risk, acceptance test and an
executable tripwire instead of code. An architecture ratchet
(`tests/architecture/test_verification_registry_ratchet.py`) now fails if any handler lacks a
verifier — "execution success = job success" cannot come back silently.

*Rejected alternatives.* (1) Porting PR#67's runtime `creative/artifacts.py` into the job layer —
unmerged branch, cross-ownership duplication (explicitly forbidden), and the job layer already has
its own evidence seam. (2) A content-addressed artifact store — a publication redesign against the
frozen expected-path contract and the bot's file-path notifications. (3) A generalized
"media verifier" for story/pdf — would have probed a PNG with ffprobe and a text file with nothing;
dialects follow the real artifacts. (4) Fail-closed-registering a verifier for `pdf_extract`
without persisting an artifact — would have broken a working capability instead of making it
honest.

*Evidence.* `tests/unit/test_job_verification_gaps.py` (dialects + verifier units),
`tests/integration/test_verification_gap_closure.py` (real FFmpeg encode for GAP-A; real pypdf for
GAP-B; zero-double Pillow chain for GAP-C; attacks A–H against the DEFAULT registry),
`tests/architecture/test_verification_registry_ratchet.py`,
`tests/architecture/test_legacy_lane_verification_gap.py` (GAP-D evidence, read-only). Mutation
proofs: verifier bypass (11 red), path-validation bypass (3 red), sha bypass (2 red) — all reverted.
Reports: `docs/audits/VERIFICATION_GAP_REPORT_2026-09-24.md`,
`docs/audits/CROSS_PR_TRUTH_2026-09-24.md`, `docs/audits/VERIFICATION_TRUTH_MATRIX.json`.

### D-0019 — A typed failure is a FAILURE of the job: 6-state taxonomy, classified retryability, stage→verify→publish, lifecycle-state notifier truth

*Problem.* Gate 5 reconciliation (task-181) reproduced four defects against the task-178/180 tree.
(1) A typed user failure (`{"success": false, "error_code": …}`) reached **`completed`** — the
dialect completed "so the notifier can translate the code", which conflated user-facing copy with
durable truth (`render_failed` + `success=False → completed`). (2) One undifferentiated `failed`
state erased retryability: `failed` was terminal for a transient ENOSPC exactly as for invalid
input, and nothing durable could tell the notifier or a future scheduler which failures are worth
retrying. (3) The `pdf_extract` lane published its sidecar artifact **before** verification: a
refused extraction (image-only PDF ⇒ `empty_artifact`) replaced and destroyed a previous valid
`<stem>.extracted.txt` and left the refused bytes at the destination (reproduced: old artifact
"OLD VALID EXTRACTION" → `''`). (4) Trace events belonging to a job carried **no `job_id`**
(`creative_render_start` observed with `job_id` absent — the observability pipeline supports
`structlog.contextvars` binding but nothing bound it).

*Decision.* (1) The typed dialect is a **failure status**, never `completed` (GAP-A). The queue
short-circuits it before verification (`typed_failure:<code>` persisted, typed result preserved
for the notifier), and verifiers refuse a typed result fail-closed (`typed_user_failure`) if one
ever reaches them — two independent layers (D-0017's "job success is a verified state" now also
means "job failure is a durable state"). (2) `JobStatus` splits `failed` into
`failed_retryable` / `failed_terminal` (GAP-B): `jobs/failure_semantics` classifies every failure
family by one principle — RETRYABLE iff the world can change to make the identical request
succeed — with per-code/per-errno/per-reason rows and tests (temporary IO, dependency unavailable,
worker crash → RETRYABLE; invalid input, unsupported operation, permission error, deterministic
handler defects, `render_failed` → TERMINAL; artifact-measurement disagreements → RETRYABLE;
unknown codes → TERMINAL, fail-closed toward visibility). Pre-task-181 rows spelling `"failed"`
read back as `failed_terminal` (`parse_job_status`). **No retry scheduler is built** (explicitly
outside scope): both failure states are terminal as implemented and the reserved
`failed_retryable → pending` edge stays out of the transition matrix (fail-closed). (3) The one
lane with a destination outside the job workspace (`pdf_extract`) gets queue-owned publication
(`ArtifactPublication`): stage at `<stem>.extracted.txt.staged` → verify → atomic `os.replace`
publish → **re-probe the published bytes** → persist success; any refusal retracts the staged temp
and preserves the previous published artifact. Workspace lanes map the same order to delivery-time
publication. (4) The queue binds `job_id` into `structlog.contextvars` for the whole execution and
emits explicit lifecycle lines (`job_processing`/`verifying`/`completed`/`failed`) — a lifecycle
event can never record `job_id = null`. (5) Notifier truth source = durable lifecycle state
(`completed` ⇒ success; `failed_retryable` ⇒ retryable-failure copy; `failed_terminal` ⇒
terminal-failure copy; non-terminal ⇒ silent), with `result.success` demoted to a second refusal,
never the truth source.

*Rejected alternatives.* (1) Keeping the complete-on-typed-failure dialect and only translating
differently — leaves `render_failed → completed` in the durable truth (the reproduced defect).
(2) A third "unclassified failure" state — the classifier is total; a catch-all state would hide
unclassified contract drift instead of failing closed. (3) Backup-then-replace publication — worse
crash semantics (`.prev` orphan states) than stage-then-swap with a re-probe. (4) Building the
retry scheduler to "use" `failed_retryable` — no repository requirement demands a scheduler, and
the mission explicitly forbids new retry infrastructure; classification alone is honest and
complete. (5) Renaming `completed`/`pending` spellings as well — reasonless migration (D-0017's
rule stands).

*Evidence.* Reproduction of all four defects on the pre-change tree (audit:
`docs/audits/GATE5_CLOSURE_2026-09-24.md`). `tests/unit/test_failure_semantics.py` (classification
table, one named test per failure family), `tests/integration/test_gate5_closure.py` (typed-failure
regression — never `completed`, notifier never succeeds; notification matrix; refused-publication
preserves the old artifact and cleans staging; happy-path stage→publish→re-probe; publish-failure
retraction; trace `job_id`; idempotency matrix incl. duplicates during PROCESSING and after
terminal failure; crash-after-rename recovery), reconciled M-suite assertions (M10b now pins the
observed RenderError path — repository behavior wins over its old docstring), plus mutation
harness `scripts/gate5_mutation_probes.py`: 6/6 probes (remove verification / force COMPLETED on
typed failure / skip atomic publish / drop job_id / notifier trusts result.success / bypass
failure_status) each GREEN→RED→restore→SHA-restored→GREEN.

### D-0020 — Execution ownership is a fencing token (`attempt`); worker transitions are fenced CAS; publication keeps the previous artifact recoverable until the durable commit

*Problem.* The final Gate 5 repair (task-181, branch `arena/01a0d5a1-nexus-ai-agent`, base
`947173c` = main + PR#78) reproduced five defects that the previous closure had either declared
fixed or filed as "documented limitations": (R1) a refused **re-probe** destroyed the previous
`<stem>.extracted.txt` (`publish` had already renamed over it; `retract` only knew the staged
name); (R2) a cancelled worker's `_mark_pending` (`WHERE id = ?`) reopened a job that a newer
execution had meanwhile **completed**; (R3) `_mark_completed` returned nothing and the ✅ hook
fired even when the row was no longer ours; (R4) a bare `{"success": false}` (no `error_code`)
completed; (R5) `_mark_processing` claimed `status IN ('pending','processing')` without checking
`rowcount`, so two processes on one database both ran the handler for one job. R2/R3/R5 share
one root cause: **no execution owned a row** — every worker-side UPDATE was conditioned on status
at best, never on *which execution* was writing. This is the pattern pg-boss fixed in issue #925
(stale `complete()` settling the newer attempt) and the textbook fencing-token failure (Kleppmann,
"How to do distributed locking").

*Decision.*
1. **Who owns a job:** the execution whose `pending → processing` CAS committed. The reservation
   is `UPDATE … SET status='processing', attempt = attempt + 1 WHERE id = ? AND status = 'pending'`
   with `rowcount == 1`; the `attempt` it minted is the execution's **fencing token**
   (`jobs.lifecycle.ExecutionClaim`, `FENCING_COLUMN = "attempt"`). A `processing` row is never
   re-claimable by a reservation (the `(PROCESSING, PROCESSING)` edge is removed from `TRANSITIONS`).
2. **Every worker transition is a fenced CAS:** `_mark_verifying/_pending/_completed/_failed` add
   `AND attempt = ?` to their status-conditioned `UPDATE` and return `rowcount == 1`. A `False`
   means "not ours any more": the worker logs `job_transition_rejected` and performs **no** state
   change, notification, publication or retraction. Claim-time structural failures (no handler)
   use an unfenced PENDING-only CAS (`_fail_unclaimed`) because no execution exists yet.
3. **Takeover is explicit:** only `resume_pending` moves live `processing/verifying` rows back to
   `pending` — at startup (rows this process is not itself executing) or expiry-gated
   (`stale_after=Δ`: rows whose `started_at` is younger than Δ are left to their owner). `attempt`
   is left untouched; the next reservation mints a new token and fences the previous owner out.
4. **Notification contract = "never lie":** hooks fire only after the fenced UPDATE committed. A
   crash between commit and hook loses that notification; durable state remains the truth.
5. **Publication (F1, option A — backup/restore):** `publish` keeps the previous artifact as
   `<stem>.extracted.txt.prev` (same-directory `os.link`, `copy2` fallback) before `os.replace`;
   ownership is re-read immediately before publication (`_owns_execution(claim, VERIFYING)` —
   the side-effect fencing point); a refused re-probe restores `.prev` by one atomic rename (or
   removes the refused bytes when no previous artifact existed); `finalize` removes `.prev` only
   after the fenced `completed` commit. The re-probe is kept — it measures the bytes under the
   final name (what readers see) and is not a duplicate of the staged-bytes verification.
6. **Bare `success: false`** is a failure with code `unspecified` (TERMINAL — a retry repeats the
   same unspecified refusal); `failure_code_of()` is the queue's single "handler said it failed"
   check.

*Options compared for the fence.* A `attempt` (chosen): minted atomically with the claim, strictly
monotonic per row, zero schema change, trivially testable, backward compatible (existing rows
already carry it). B execution UUID: same guarantees but a new column + no ordering (cannot
tell "older" from "different"). C lease + owner + expiry as the fence: wall-clock dependent, clock
skew across processes, and still needs a token for the write-side check — kept only as the
*takeover policy* (`stale_after`). D single-process invariant + fail-closed: no executable
invariant exists (bot, webhook and CLI each open a queue on the same db path). E hybrid A+C:
this is what was built (A fences, C-style expiry governs takeover).

*Options compared for publication.* A backup/restore (chosen); B versioned files + pointer
(new naming contract for every consumer); C stage + verify + atomic replace, drop the re-probe
(re-probe proven not redundant — it is the only check after the rename); D two-phase journal and
E "publish transaction" (both more machinery than the guarantee needs). **This supersedes the
D-0019 rejection of backup-then-replace**: D-0019 feared `.prev` orphans; the lane now removes a
stray `.prev` before publishing, `finalize` removes it after commit, and the crash between publish
and commit is covered by `test_t11_crash_between_publish_and_reprobe_recovers`. Stage-then-swap
alone was proven to destroy the previous artifact on a refused re-probe (R1).

*Rejected.* Transactional outbox for notifications — it solves dual-write *delivery* (DB + broker,
at-least-once + consumer idempotency); Gate 5 requires only that a success is never announced
without a committed `completed`, which the fenced CAS result already gives. Token-aware storage to
close the residual window between the ownership re-read and `os.replace` — out of scope; the
window is documented in JOB_LIFECYCLE.md §2a and can only be entered by a takeover during that
interval, never by a concurrent reservation.

*Evidence.* OLD RED on `947173c`: `tests/integration/test_gate5_execution_fencing.py` 19 failed /
1 passed (R1 `'fresh extraction' == 'OLD VALID EXTRACTION'`, R2 `PENDING is COMPLETED`, R3
`['me'] == []`, R5 `2 == 1`). NEW GREEN: 21 passed; full `pytest -m "not slow"` green; mutation
harness `scripts/gate5_mutation_probes.py` 17/17 (M1–M10 + the six D-0019 probes) with
BASELINE GREEN → MUTANT RED → SHA-restored → GREEN. Sources: pg-boss issue #925; M. Kleppmann,
"How to do distributed locking" (fencing tokens); Python `sqlite3.Cursor.rowcount`; SQLite
atomic commit; Python `os.replace` (atomic same-filesystem replace, previous inode not
preserved); Oban's `fetch_jobs` (available-only claim minting `attempt`) and `Lifeline` rescue
(expiry-gated takeover) as the mature-implementation reference for options A/E.

### D-0023 — Continuum evidence is a contract, not a report: 95% per pack is a real gate, the snapshot verifier fails closed, and both are defended by an executable threat model and a replayable mutation campaign

*Problem.* Three parallel lineages disagreed about Continuum truth. `main` (`6624a13`)
shipped a pack-coverage harness with an 85% bar that nothing in CI ran, while the
roadmap goal was 95%; PR #95 made snapshot verification stricter but was red on the
Python 3.10 parity leg (a comment-only module's implicit return counted as surface);
PR #98 healed that leg and claimed mutation results that could not be replayed. The
committed `.nexus/continuum.json` anchored `52329e6` with an AST-counted
`test_count_expected` of 649 while pytest collected thousands of cases, and the
verifier parsed `git status --porcelain -z` through a helper that stripped the
first record's leading space.

*Decision.*
1. **Option A — 95% is the acceptance contract.** `ACCEPTANCE_THRESHOLD = 95.0`,
   per pack, on a canonical run (exactly `DEFAULT_TEST_TARGETS`, derived from
   `PACK_TEST_TARGETS`, every composed pack, default root) whose measurement is
   verified (child exit 0; pytest passed, 0 failed/errors/deselected; nonce-bound
   trace artifact with exact keys; non-empty surfaces; no mapping/orphan issue).
   Everything else is a *diagnostic* run that exits 1. Option B (a documented
   difference between the 85% bar and the 95% goal) was rejected because the
   packs can meet 95% honestly: slideshow was the only pack below it (93.55%) and
   reached 97.89% through behavioural invariant tests, not exclusions.
2. **Target integrity is derived, not listed.** `PACK_TEST_TARGETS` must name
   exactly the composed packs; test modules importing a pack are classified by AST
   into mapped / declared host-layer importers (`HOST_LAYER_PACK_IMPORTERS`, each
   with a reason) / orphans. An orphan or stale mapping makes the canonical run
   unverified.
3. **The snapshot verifier fails closed** on every row of the threat model in
   `continuum/snapshot.py`; Git questions it cannot answer (no Git, shallow
   history, unreachable commit) raise instead of guessing; the test count is the
   pytest collection count in an isolated environment.
4. **D-0006 stands for the committed snapshot.** `.nexus/continuum.json` records
   an interpreter and dependency fingerprint, so it cannot verify on every CI
   interpreter; it stays a release-cut record, republished with `nexus continuum
   publish` from a clean checkout. CI gates the **verifier**, not that record:
   `scripts/continuum_gate.py` publishes a snapshot in a fresh clone of the commit
   under test, requires `verify` to accept it and to reject 27 attacks with the
   expected diagnosis, and reports the committed record with `blocking: false`.
5. **Mutation results must be replayable.** `scripts/continuum_mutations.py`
   applies every catalogued mutation (81, version-scoped where the line only exists
   on one interpreter), runs its killing tests in a fresh interpreter, restores the
   file and checks it by sha256. A survivor fails the run; the answer to a survivor
   is a stronger test, never a deleted mutation.
6. **CI enforces it on the exact SHA.** The `continuum-evidence` job (3.10/3.11/3.12,
   no soft-fail, full history, HEAD == `GITHUB_SHA`, emptied artifact directory)
   runs coverage, the gate and the campaign twice each with `cmp`, re-checks the
   coverage artifact with `--verify-artifact`, writes `SHA256SUMS` and uploads
   `continuum-evidence-<sha>-py<ver>`. The `ci` mutation family attacks this job's
   own YAML, so softening it is a killed mutation, not a silent edit.

*Rejected.* A `coverage.py` dependency (the stdlib `trace`/`dis` harness already
measures the compiler's line table; a new dependency buys nothing the contract
needs). Gating CI on the committed snapshot (every interpreter leg would report
environment drift by construction). Keeping the 85% bar "for now" (a gate below the
stated goal is a nominal gate).

*Evidence.* Recorded in the PR that lands this decision with run IDs and artifacts:
coverage ACCEPTED and byte-identical across two runs; gate control accepted and
27/27 attacks rejected; mutation campaign with every applicable mutation killed and
restored.

---

### D-0024 — The causal ledger is evidence, never authority: a hash-chained journal beside the durable queue, and a fail-closed Artifact Passport projection (task-231)

*Problem.* The Foundation-Convergence invariant — one real input, one plan,
one authorized execution, one real artifact, one independent verification,
one **durable causal history** — stopped one step short: the durable row and
the verification block carried the facts, but nothing durably recorded the
*account* (enqueue → reservation → verification → terminal) or made any
post-hoc rewrite of that account detectable. Parallel agent-intelligence
proposals (PRs #126/#127/#150) each grew their own in-memory graph instead —
exactly the "required durable fact exists only in memory" failure the
contract forbids.

*Decision.*
1. **One journal, beside the authority.** `provenance.CausalJournal` is an
   append-only, hash-chained SQLite sidecar (`*.causal.sqlite3`) recording
   every durable queue transition AFTER its commit, keyed by the system's own
   identities (job id, idempotency key, fencing attempt). It never shares the
   queue's transaction: a shared transaction would let ledger failure veto
   execution — handing the ledger authority — so that was rejected. The cost
   (a crash window) is paid honestly: detectable holes, a labeled
   backfill (`backfilled: true`), and a passport that downgrades, never
   invents.
2. **The observer is fail-safe by contract.** `QueueLedgerObserver` records
   facts, never decisions; its failure is a logged degradation
   (`causal_ledger_observe_failed`) and can never change a job outcome
   (proved by `test_broken_ledger_never_breaks_a_job_and_is_visible`).
3. **The passport fails closed.** `PassportBuilder` is a read-only projection
   of (verified chain + authoritative row + fresh byte re-measurement via the
   runtime's own `sha256_file`), typed VERIFIED /
   VERIFIED_WITH_LIMITATIONS / INCOMPLETE / COMPROMISED, with its
   reconciliation findings published inside the document. Digests bind to
   canonical content, hashes are domain-separated, and transition records are
   exactly-once under (kind, job, attempt).
4. **Known ceiling, documented.** A fully consistent rewrite of journal + row
   defeats any local verifier; the published `journal_head` is the anchor a
   future signed checkpoint closes. Declared, not hidden.

*Rejected alternatives.* A shared-transaction ledger (authority leakage);
Merkle trees now (single-writer, small logs — the chain is the honest fit;
 anchoring can add trees later); making the passport a stored document
(becomes a second source of truth); recording handler-claimed facts
pre-verification (would journal unverified claims as if they happened).

*Evidence.* `tests/unit/test_provenance_chain.py` (attack matrix),
`tests/unit/test_provenance_journal.py` (dedupe/crash/corruption),
`tests/integration/test_provenance_queue_recording.py` (failure proofs:
duplicate enqueue, payload conflict, crash, broken-ledger fail-safety,
takeover/fencing, backfill),
`tests/integration/test_provenance_passport_e2e.py` (real FFmpeg artifact:
VERIFIED → tamper → COMPROMISED → limitation), and CI on the landing PR's
exact head SHA. Design view: `architecture/PROVENANCE_LEDGER.md`.

*Hardening (review pass on the same decision, task-231).* Five
review-driven corrections, each enforced by a named test:

1. **Cross-process serialization.** The head-read → hash → insert sequence
   now runs inside one `BEGIN IMMEDIATE` write transaction (retry ×3 on
   `IntegrityError` as defense-in-depth for foreign writers). Two real OS
   processes appending to one sidecar can no longer read the same head; a
   real-process storm test proves gapless `seq`, intact `prev_hash` chain,
   zero lost events under contention, and clean recovery afterwards.
   `connect_timeout` is a constructor policy and surfaces `sqlite3`
   busy conditions instead of hiding them.
2. **Conflict quarantine, never silent absorption.** A redelivery that
   matches an existing `dedupe_key` but carries different evidence claims
   (`status`, `error`, `payload_digest`, `result_digest` — timestamp/detail
   legitimately differ) raises `CausalConflictError`; the rejected claim is
   quarantined as an `EVENT_CONFLICT` observation quoting the rejected
   claims and the kept record. The quarantine write is best-effort: if it
   itself fails (storage loss), the failure is logged and the raised error
   carries the full rejected event — the conflict is never silent, and the
   kept truth is never overwritten. Identical redelivery remains an honest
   duplicate. (Multi-attempt honesty, same pass: a superseded attempt's
   terminal record is history, never a divergence — the passport
   cross-checks the live row against the CURRENT attempt only.)
3. **Takeover truthfulness.** Restart/shutdown re-lists record takeover
   events only for rows with a real in-flight attempt (fencing token ≥ 1);
   a pending row that was never owned yields no fabricated ownership
   transfer (its first-ever reservation is the takeover, honestly).
4. **Explicit status-unknown degradation.** `get_job_facts` never raises on
   an unparseable persisted status; facts carry `status_known=False`, the
   passport reports `COMPROMISED` with `unparseable_row_status`, and
   backfill reconstructs only the enqueue (nothing it cannot prove).
5. **Degradation at one policy point.** `provenance.paths.try_open_causal_journal`
   is the single composition-root entry: corrupt/locked sidecar → `None` +
   `causal_journal_unavailable` warning; bot/webhook runs observer-less,
   CLI drain/backfill degrade with echoed reasons, `nexus jobs passport`
   exits 3 on unreadable evidence. The execution plane never dies because
   evidence storage failed — and nothing pretends evidence exists.
6. **No false continuity after a witnessed gap.** When the journal already
   carries a terminal transition for an attempt but lacks the matching
   `JOB_RESERVED`, the journal has *affirmatively witnessed later steps and
   not that one* — the record was never written, not lost. Backfill must
   therefore refuse to synthesize the reservation (incomplete history stays
   incomplete; the passport keeps flagging the gap), while the ordinary
   crash-window case (journal simply silent) is still reconstructed labeled.
   A journal/row disagreement is evidence, never auto-healed. Also adopted
   on the drain path: `nexus jobs resume` degrades on `CausalConflictError`
   with an explicit warning — a refused reconstruction never vetoes
   execution (regression: `tests/unit/test_backfill_no_false_reservation.py`,
   `test_resume_survives_journal_evidence_conflict`).

### D-0025 — The Nagar backbone is an intent-first loop; the first vertical slice is the single-project intent loop, and reverse engineering is the first capability over it

*Problem.* A creative-direction proposal argued that reverse engineering a trending reference into
an editing recipe should be Nagar's first big capability. Measured against the merged tree, that is
the wrong first slice: the attractive capabilities (reference → recipe, parallel variants, social
feedback, pack marketplace) are all *projections* of one backbone that did not exist. The merged
execution chain is proven — `CommandBus`, capability packs, the single FFmpeg lane, measured
verification, the six-state job lifecycle — but the studio `Project` is pure and in-memory
(`creative/studio/models.py` recomputes a derived `state_hash` on every construction), the render
worker builds a throwaway project per job (`creative/render_jobs.py`:
`project_id=f"shot-{payload.idempotency_key}"`), and nothing bound a measured artifact to an intent
or a durable project revision. There was no typed intent anywhere in `src/`.

*Decision.*
1. **The backbone is the loop, not a feature.** `Intent → Creative Graph → Capability Compiler →
   Policy/Authority → CommandBus → render lane → Verification → Artifact + Lineage → back to the
   graph`. A proposed capability that is not an entry or exit point of this loop is not ready.
2. **The first vertical slice is the smallest full loop** — *one asset, one intent, one verified
   artifact* — over the **already-executing** operation matrix. The slice adds the three missing
   seams (a typed intent; a creative graph; artifact lineage) and **no new media operation and no
   new pack**. It is implemented in `src/nexus_ai_agent/creative/spine/`: `Intent` +
   `RulesIntentResolver`, `RulesCapabilityCompiler` (resolves every operation through the
   `CapabilityRegistry`, refusing an unknown one *before* dispatch), `GraphIntentPlanner`,
   `CreativeExecutionSpine` (dispatches through `CommandBus` only, schema-2 actor+provenance when an
   actor is configured), and the append-only `CreativeGraph` with `ArtifactRecord`/`EvidenceRecord`.
3. **Reverse engineering is the first capability over the backbone, not the backbone.** It ships as
   `reference → CreativeRecipe → Intent` behind a `RecipeAnalyzer` port. The only implementation is
   the deterministic `RulesRecipeAnalyzer`, which derives a recipe from supplied structural hints and
   abstracts a *strategy* (never a copy); it carries an explicit low confidence and a "do not copy
   the reference" constraint. Real perceptual analysis is a recorded gap, not a claim.
4. **Multiverse, closed-loop social feedback, physics/atmosphere packs, the pack marketplace, and
   creative-intelligence/style-DNA are deferred** with evidence-based triggers, recorded in
   `docs/architecture/CREATIVE_DIRECTION.md` §6. Each enters as a compiler input, a graph projection,
   an exit point, or a pack — never as the backbone.
5. **Evidence-first extends to the graph.** Any statement about *why* an artifact looks the way it
   does carries a confidence and the evidence it rests on; the D-0017 invariant ("job success is a
   verified state, not a handler's word") is extended so an artifact node binds its transaction,
   resulting `state_hash` and evidence, and a refused command produces no artifact at all.

*Rejected.* (a) Reverse engineering first — it had nowhere to attach an extracted recipe and becomes
a one-shot trick. (b) A new "AI editor" tool surface — the frame is intent and constraints, and a
tool palette is the thing the frame replaces. (c) Building the graph *and* a new capability in the
same slice — a slice that changes two things cannot tell you which one broke. (d) Asserting style
DNA as fact — an unlabeled pattern claim violates the evidence-first rule. (e) A second dispatch path
for the spine — it reuses `CommandBus`, so Policy and Authority stay authoritative.

*Evidence / confirmation.* The slice's own guards are named and runnable:
`pytest -q tests/unit/test_creative_spine.py tests/unit/test_spine_mutations.py
tests/architecture/test_spine_boundary.py` — the loop, lineage, policy-refusal and no-copy cases; the
spine-is-not-a-second-write-path boundary; and 7/7 mutants killed. The
`docs/architecture/CREATIVE_DIRECTION.md` §2 table is reproducible from the tree. Honest limits: the
graph and lineage are **in-memory** (durability is the next trigger in §6), the reference analyzer is
**heuristic**, and the compiler's rules table is deliberately small. `Intent != Authority`: the spine
proposes, the bus disposes.

**Amendment — plan atomicity (task-221, 2026-09-30).** The slice's first iteration dispatched a plan
step by step and committed each step through the bus, so a plan whose *later* step was refused left
the earlier steps committed (revision advanced, artifact nodes written) — contradicting the
"refused command produces no artifact" invariant above. A plan is only meaningful as a whole, so the
run is now **transactional**: on any step failure the spine undoes the steps already applied through
the bus's own `system.undo` path (never a private write path) and retracts their artifact nodes. A
failed run leaves the project content unchanged (`state_hash` restored) and no artifact/evidence in
the graph; the bus's `state_revision` remains monotonic by design, so rollback restores *content
identity*, not the revision counter. If the rollback itself is refused (e.g. an actor authorized to
apply but not to undo), the spine raises `SpineRollbackError` loudly rather than masking the
original failure. Guarded by `test_a_failed_multi_step_run_leaves_no_committed_step`,
`test_a_successful_multi_step_run_still_commits_every_step`,
`test_rollback_goes_through_the_bus_and_can_be_refused`, and two new mutants
(`failed_plan_keeps_the_steps_it_already_committed`,
`rolled_back_run_keeps_its_artifact_nodes`).

**Amendment — transaction-scoped rollback (task-222, 2026-09-30).** task-221 made the rollback
"undo the most recent editable transaction", once per applied step. That is only sound if no other
actor commits in between; under a concurrent interleaving it rewinds a **foreign** actor's committed
edit and leaves the spine's own half-applied step in place — silent cross-actor corruption (failure
mode D). The spine now records the transaction id the bus returns for each of its own steps and
undoes only while the newest editable transaction is one it owns; if a foreign edit is newest, the
rollback **fails closed** with `SpineRollbackError` instead of touching foreign work. Artifact/evidence
nodes the failed run wrote are still retracted on every failure path, so a partial rollback leaves no
orphan node. Two more reliability gaps are closed in the same slice: a duplicate delivery of a
*successful* intent is replayed from an in-process exactly-once cache (an intent_id reused with
different content is refused, never re-applied), and step command ids carry the step index so a plan
that repeats an operation cannot collide on the bus idempotency fingerprint. `studio/` was not
modified — the fix stays inside the spine's own zone. Guarded by
`test_failed_run_never_rolls_back_a_foreign_edit`,
`test_duplicate_delivery_of_an_intent_is_idempotent`,
`test_duplicate_intent_id_with_different_content_is_refused`,
`test_a_crash_between_commit_and_graph_write_is_bounded`, and two new mutants
(`rollback_ignores_transaction_identity`, `duplicate_delivery_reapplies_the_plan`), 9/9 killed.


**Amendment — bus-level, transaction-scoped undo (task-223, 2026-10-01).** task-222 moved the
foreign-edit guard into the *spine*: before each undo it read the bus history and compared the newest
editable transaction id to its own. That check cannot be atomic — `bus.history` is read under the
lock, the lock is released, and only then is `system.undo` dispatched, so a foreign actor can commit
in the gap (classic TOCTOU). Worse, the bus's `system.undo` accepted no transaction identity at all,
so *any* caller that dispatched it (the spine, a pack, a runtime call site) rewound whatever
transaction was newest — a foreign edit included. The defect lived in the bus primitive, so the fix
belongs there.

Decision: **Option A — the identity gate is enforced inside the `system.undo` stage-9 handler**, which
runs under the same bus lock as the state swap. `UndoCommandInput` gains an optional
`transaction_id`; when supplied, the handler refuses unless it equals the newest editable
transaction's id, raising `UndoConflictError` (a `CommandExecutionError`, so no state change is
committed). Because the check and the snapshot restore are one linearizable critical section, a
concurrent foreign commit between a caller's read and its dispatch is *seen* by the gate and refused —
the foreign edit is never rewound. When `transaction_id` is absent the operation is unchanged
(classic NLE "undo the most recent edit"), so existing runtime/pack call sites that dispatch
`system.undo` with empty input are unaffected. The spine now passes its recorded transaction id and
translates `UndoConflictError` into `SpineRollbackError`; its caller-side pre-check is **removed**
(superseding the task-222 mechanism, which this decision replaces).

Rejected. (b) *Spine stops relying on `system.undo`* — a private spine-side inverse/compensation path
would become a second write path and bypass the bus's policy/authority checks. (c) *Staged command
DAG with one final commit* — the largest change; it needs a staging layer, a commit protocol and a
crash-recovery story, and is justified only once multi-step plans need crash-atomic commit, not for
undo-scoping. `system.undo` remains a newest-only rewind by design: the full-state snapshot model
(one `state_before` per transaction) makes an arbitrary-index rewind unsound, so identity is a
*guard*, not a random-access pointer.

Scope of the guarantee (no overclaiming): the check and the snapshot swap are **atomic within
one handler run** and **linearizable across threads sharing one `CommandBus` instance** — that
is the race this closes. Multiple agents are safe only when they share that one instance;
separate bus instances have separate in-memory history and project, and **no cross-instance
undo is claimed**. Multiple processes and restart are **NOT VERIFIED**: the bus, its history
and its snapshots are in-memory and per-instance, so durable/identity-addressed undo across
processes is a future trigger. No new durable state is added, so the task-222 bounded crash
divergence (commit present, graph node absent) is unchanged.

Correction to the task-221 amendment's wording: "a failed run leaves the project content
unchanged" holds only when nothing interleaves. In the concurrent case the run **cannot** undo
its own already-applied step without rewinding the foreign newest edit, so it fails closed with
`SpineRollbackError` and that step **remains** in the project (last-writer-wins) — loudly, never
silently, and the foreign edit is untouched. No artifact node is ever left for work that did not
complete. `test_failed_run_never_rolls_back_a_foreign_edit` pins both surviving markers.

Guarded by `tests/unit/test_command_capability_contract.py::TestUndoIdentity` (matching identity
rewinds; stale/unknown identity refused with the foreign edit intact; absent identity still undoes
the newest; identity on an empty stack is refused; the two-thread
`test_race_b_identity_closes_the_check_then_act_window`), the spine test
`test_failed_run_never_rolls_back_a_foreign_edit` (now asserting `__cause__ is UndoConflictError`),
and `tests/unit/test_undo_contract_mutations.py` — 4 tests, 3 mutants killed (gate disabled; wrong
field compared; comparison inverted). `docs/architecture/COMMAND_CAPABILITY_CONTRACT.md` §`system.undo`
records the contract.

### D-0026 — Asset Library: the closed MIME allowlist is decided by the ISO-BMFF *major brand*, and a replay never touches the original's staging file (task-266)

Two defects in the Asset Library ingest path, found on the PR #210 head (`a6154a4`) by review and
reproduced here before fixing.

**1. `ftyp` is a container signature, not a media type.** `detect_media_type` returned `video/mp4`
for any header with `ftyp` at offset 4. HEIC/HEIF and AVIF stills, QuickTime movies, 3GPP/3GPP2
files and iTunes audio share that box, so each was admitted as `MediaKind.VIDEO` through a
"closed" allowlist that lists none of them. Decision: only the **major brand** (bytes 8..12)
decides, against `MP4_MAJOR_BRANDS` (`isom`, `iso2`..`iso9`, `mp41`, `mp42`, `avc1`, `M4V `,
`dash`), taken from the MP4 Registration Authority registry (<https://mp4ra.org/registered-types/brands>).
The *compatible-brands* list is deliberately ignored: a HEIC file may list `mp42` as compatible and
must still be refused. Adding a brand is an explicit, tested decision. One function serves both the
live ingest and the crash-recovery re-classification, so one fix covers both.

**2. A replay overwrote the only recoverable copy.** `_resolve_existing` staged the replay stream
onto `existing.staging_key` and compared afterwards. `os.replace` had already destroyed the
original by then: an empty replay wiped it (then failed `AssetVersion.size_bytes >= 1`), and a
replay arriving before Tx2 (no recorded digest) silently *became* the asset. Decision: the replay
is staged under a **fresh key**, compared with the original's identity, and removed on every exit
path. The reference identity is, in order: the digest/size recorded by Tx2; a fresh measurement of
the intact original staged file; nothing (original lost), in which case a non-empty replay is
adopted as the new staged original and an empty one is refused. Any mismatch is a typed
`IdempotencyConflict` and the original stays recoverable.

Reproduced first: 14 of 26 brand tests and 6 of 10 replay tests failed on the unfixed code.
Guarded by `tests/unit/test_asset_library_mime_brands.py` (39 tests) and
`tests/integration/test_asset_library_replay_safety.py` (15 tests, including the live-ingest and
crash-recovery HEIC refusals). Mutation proofs: all five replay mutants killed (replay staged on the
original's key; comparison disabled; cleanup removed; empty-body guard removed; recorded Tx2 identity
ignored); of three MIME mutants two are killed and the third (`len(header) >= 8` instead of `>= 12`)
is an **equivalent mutant** - a short slice can never equal an allow-listed brand - so no test can
distinguish it.

Scope (no overclaiming): this classifies by container signature only; it is not a safety scan and
does not parse the stream. QuickTime, HEIF/AVIF and 3GPP are *refused*, not supported. Concurrent
same-key replays are serialized by the `UNIQUE(project_id, idempotency_key)` constraint at Tx1.
Within one process, `_replay_lock_for` serializes interrupted-ingest recovery per database and
idempotency key; the replay safety suite covers matching and conflicting concurrent replays, including
32 repeated two-different-replay rounds. Cross-process serialization and PostgreSQL row-lock behavior
are not verified here and remain **DEFERRED** pending the independent real-PostgreSQL interleaving test.

### D-0027 — Audit findings are closed by code with a guard, never by a note: the 2026-10-15 full-audit remediation

*Problem.* The 2026-10-15 full audit (published on PR#198, comments 6190228525 and 6190229601;
cross-reference on PR#217) found that `main` at `6b398565` could not survive its own first
message: every free-text message crashed because `storage/db.py` handed out SQLAlchemy
`AsyncSession`s while the handlers called SQLModel's `session.exec` (A-01). Around that crash sat
structural debt that no single PR had owned: thirteen feature modules building private
`sqlite:///` engines so a PostgreSQL deployment silently ran *two* databases (A-02, A-02b); ten
commands still answering with canned strings (A-03); a dashboard API that was open when its token
was unset (A-06); a self-updater that ran `git pull`/`pip install` *blocking* on the bot's event loop
without timeouts (A-07); CI running on every branch push without permissions or timeouts (A-08);
`Referral`/`ReferralCode` declared twice with different constraints and glued with
`extend_existing` (A-09); md5 content hashes, referral codes that embedded the Telegram id and were
forgeable, deprecated `utcnow()` and a `/tmp` default for persistent creative state (A-12); and
imports that worked only through implicit re-exports (A-13). Previous missions (Mission 1,
Mission 2 forensic assurance) were *assurance only* by owner instruction; on 2026-10-15 the owner
granted full remediation authority on the session branch.

*Decision.*
1. **Every finding closes with a regression test that fails on the old code**, or it is not
   closed. A-01: `tests/integration/test_real_session_factory.py` drives the helpers through the
   real factory (4/5 fail on the old code). A-07: `test_do_update_does_not_block_the_event_loop`
   (heartbeat keeps ticking during a slow step; mutation-checked by restoring the blocking calls).
   A-02: `tests/unit/test_sync_engine_resolution.py`. A-09: `tests/unit/test_referral_models.py`.
   A-03: `tests/unit/test_surface_moderation.py`, `test_surface_viral.py`,
   `test_surface_registration.py`. A-06: `tests/unit/test_dashboard_api.py`.
2. **One database per deployment (law R19).** `storage.db.sync_engine()` is the single
   synchronous resolution point and mirrors `get_session`: `NEXUS_DATABASE_URL` wins (psycopg v3,
   `pool_pre_ping`), else the configured SQLite file (`check_same_thread=False` because callers run
   in `asyncio.to_thread`, same busy timeout as the async engine). One cached engine per process,
   disposed when the URL changes. Feature modules keep their `_sync_engine` *names* (tests
   monkeypatch them) but delegate; composition roots pass `sync_db_path_for(settings)` so an
   explicit `Settings` object still pins SQLite while PostgreSQL deployments no longer grow a
   second database. Tables are created with dialect-agnostic `create_all`, never hand-written
   SQLite DDL. The structural guard: no `src/` module outside `storage/db.py` may contain a
   `sqlite:///` URL.
3. **One definition per table.** `storage/models.py` owns every table; the migration-matching
   (strict) `Referral`/`ReferralCode` definitions are the only ones, `features/referral.py`
   imports them. `extend_existing=True` is banned as a reconciliation device — it hides exactly
   the constraint drift the audit found.
4. **Fail closed, bounded, explicit.** Dashboard without a token → `503` naming
   `NEXUS_DASHBOARD_TOKEN`; updater steps off-loop with timeouts (git 300 s, pip 1200 s, release
   probe 15 s); CI on `main` pushes, `v*` tags and all PRs only, read-only workflow permissions,
   per-job `timeout-minutes` sized from measured run durations; `maintenance.yml` pinned to the
   same action SHAs.
5. **Honest surfaces, owner-gated by default.** The last ten canned commands became
   `bot/surface/moderation.py` (owner-only `/mod_config` `/warn` `/mute` `/unmute`; `/reputation`
   of *others* owner-only; Telegram `restrict_chat_member` attempted and its outcome reported, never
   claimed) and `bot/surface/viral.py` (`/viral_post publish` owner-only). The moderation engine is
   *wired* for the first time: a group-message ingress in group −1 after the access guard stops
   propagation of a removed message. `/vision` calls the real `GeminiEngine.vision` with a 10 MiB
   guard; `/leaderboard` is an alias of `/xp_leaderboard`.
6. **Secrets are random, hashes are sha256, time is explicit.** Referral codes come from
   `secrets` over an unambiguous alphabet with a collision loop; legacy stored codes stay valid
   because lookup is by stored value. Every `datetime.utcnow()` is replaced by an explicit naive-UTC
   helper that keeps the stored representation. `creative_temp_dir` defaults to `data/creative`
   (next to the SQLite file); `/tmp` is opt-in via `CREATIVE_TEMP_DIR`.
7. **Declared dependencies are the imported ones.** `deptry src` runs in the CI lint job with an
   explicit `[tool.deptry]` policy: optional integrations (`nacl`, `gtts`, `mega`,
   `imageio_ffmpeg`) are allow-listed as undeclared-by-design rather than promoted to new extras,
   so the extras matrix (`scripts/extras_matrix.py check`) stays unchanged.

*Rejected.* (a) Keeping `extend_existing` and merging the two referral schemas "softly" — it is
exactly the mechanism that let the drift ship. (b) A per-module engine cache (`lru_cache` per
path) — it retains disposed engines and bypasses the single switch. (c) Promoting the optional
integrations to extras — four new CI legs for packages nothing in CI exercises. (d) Treating the
README "Simulated" rows as documentation debt — they were *false* (every command had been real
since the surface waves); a stale honesty table is a dishonest one. (e) Fixing the updater by
shortening the subprocess calls while keeping them on the loop — the loop still stalls.

*Evidence / confirmation.* Branch `arena/26f7d958-nexus-ai-agent`, commits `2c2ebaf`, `9d31b39`
and the round-1 commit referenced in `CHANGELOG.md` `[Unreleased]`. Gates on the branch:
`ruff check .`, `ruff format --check .`, `mypy src` (291 files), `deptry src`,
`python scripts/extras_matrix.py check`, `python -m nexus_ai_agent.diagnostics.truth`, and
`pytest -m "not slow"` — 3988+ passed / 31 skipped, also clean under `-W error::DeprecationWarning`.
Honest limits: A-10 (dead modules), A-11 (`_process_job` complexity 63), A-15/A-16 (documentation
debt) remain open findings tracked on the board; the daily `maintenance/backup-db` failure is
unexplained because Actions job logs are not reachable from the remediation environment; no live
PostgreSQL run was performed in this environment — the PostgreSQL resolution is asserted on the
engine URL/driver (SQLAlchemy engines are lazy) and the dialect-agnostic DDL on SQLite.

*Governance recovery (GOV-1/GOV-2, 2026-10-15).* Two findings against the board's own evidence
chain were closed by the same rule. GOV-1: the referee mutation `pr_branch_self_exclusion_removed`
survived because its test was vacuous (exit 2 for an unrelated reason); the test now proves the
reason and the campaign reproduces 14/14. GOV-2: the Gate-5 campaign's "11 + 5 = 16" was a count
error over 17 probes, five of which were silently *not applied* (anchor drift), and the harness
run in an isolated worktree imported the editable-installed production package, so a campaign could
report "0 caught" while mutating nothing. Decision: a mutation harness is only evidence when (a) every
anchor occurs exactly once in its target — enforced by a unit test, not by the campaign's own
"NOT APPLIED" line; (b) the harness imports the tree it mutates (`PYTHONPATH` pinned); (c) a probe
weakens *every* layer that guards the invariant (M2–M4 are multi-edit: fenced SELECT + ledger status
filter + fenced UPDATE), because an equivalent mutant is not a surviving mutant; (d) both campaigns run
in CI (`governance-mutations`) inside a detached worktree with a 25-minute cap. Rejected: running the
campaigns against the job's own checkout (a crash would leave the tree mutated for later steps) and
dropping `AND attempt = ?` outright in the mutants (changes the binding count → sqlite error → red for
the wrong reason).

*Round 2 — live PostgreSQL and the composition root (2026-10-15).* The PostgreSQL blocker was
lifted with a local PostgreSQL 16.2 (+pgvector) and immediately paid for itself: finding **A-17**
— every Telegram id column was a 32-bit INTEGER on PostgreSQL, so a PostgreSQL deployment could not
process a message from a post-2021 account or a supergroup. Decision: a *dialect-aware* column type — the named `TypeDecorator`
`storage.models.TelegramId` (`impl = BigInteger`; `load_dialect_impl()` returns
`Integer()` for the sqlite dialect and `BigInteger()` for every other one) —
rather than a plain `BigInteger`, because SQLite's
INTEGER is already 64-bit and `INTEGER PRIMARY KEY` must remain the rowid alias — the SQLite schema
and every existing SQLite file are untouched, and the Alembic revision `b5d8e2f4a917` is PostgreSQL-only
and type-only. Rejected: (a) `BigInteger` everywhere (forces a batch table rebuild of every SQLite
install for no gain); (b) widening only `user.telegram_id`/`chat.chat_id` (the feature tables hold the
same ids); (c) leaving the LangGraph golden stale (its payload includes the Alembic head by design —
the human-only `nexus checkpoints golden update` was run and the single-field delta proven by
re-hashing). Validation rule confirmed: a finding is "deeper validated" only by a test that drives the
*real* entry point (`on_message`, `build_application`, the real session factory) and that fails on
`main` for the audited reason.


### D-0028 — A test that writes to the configured database is a destructive program: opt-in, nonce scope, and a survival assertion

*Review closeout of the task-270 P1 layer (PR#219, 2026-10-17).*
`tests/integration/test_postgres_single_engine.py` opened with
`DELETE FROM forcejoinconfig WHERE enabled IS true` — an unscoped statement running against
whatever `NEXUS_DATABASE_URL` names, which is the variable an operator points at the real
database. It was green in CI only because CI aims it at a disposable service container; the
module's own docstring offered "a local server" as a supported target, so a developer running
`pytest` against a development or Neon database lost every chat's enabled force-join
configuration.

Decision: a test that writes to a *configured* database is treated as a destructive program,
with three independent safeguards, because any one of them can be defeated:

1. **An explicit second opt-in** (`NEXUS_PG_TEST_DESTRUCTIVE=1`) in addition to
   `NEXUS_DATABASE_URL`, set by the CI job that owns the disposable database. The opt-in is a
   safeguard, not the fix — it does not make an unscoped delete safe.
2. **Every write is scoped to a per-run nonce** — no write may modify or delete a row the
   test did not create. Read-only queries may inspect pre-existing rows: the survival
   assertion *needs* the baseline `_enabled_force_join_chat_ids()` reads. Enforced
   statically by `tests/unit/test_pg_integration_safety.py`, which walks the module's AST
   and fails on any `text(...)` `DELETE` without a nonce-scoped `WHERE` (and on any
   DDL/`UPDATE`/`TRUNCATE`).
3. **Survival is asserted, not assumed**: a module-scoped fixture snapshots the enabled
   configurations before the module and asserts afterwards that none disappeared, and a
   dedicated test drives the gate with a foreign enabled configuration and proves it
   survives.

The assertion that needed the empty table was **redesigned**, not merely guarded: the
force-join gate answers "does any enabled configuration exist", so the test compares its
verdict with the table's own state instead of emptying the table to make the comparison
trivial. On the disposable CI database that is exactly the original assertion.

Rejected: (a) keeping the delete and documenting "run against a scratch database" — an
operator's `NEXUS_DATABASE_URL` is one typo away from the real one; (b) skipping the module
outside CI — a silent skip is not coverage, which is why a unit test pins the opt-in in the
workflow; (c) creating a per-run database — `CREATE DATABASE` is not granted on every hosted
PostgreSQL (notably Neon), so it would have traded a data-safety guarantee for a
coverage gap on exactly the deployments the test exists to protect.

### D-0030 — Knowledge retrieval V1: evidence over convenience — a vector hit is not evidence until the registry vouches for it (task-273)

**Date recorded:** 2026-10-24 · **Status:** implemented under owner-mandated task-273; agent-authored record, **not** an owner acceptance — owner review happens on PR #245. **Identifier note:** the D-0029 slot is reserved for the app-first product frame (owner direction stated 2026-10-20, proposed by PR #240, explicitly awaiting owner acceptance) and must not be reused here. · **Scope:** `knowledge_retrieval/`, `adapters/llamaindex_retrieval.py`, CLI `knowledge`, migration `d4e1c0a79b21`

**Decision.** The LlamaIndex-backed knowledge subsystem ships with four non-negotiable semantics:
(1) **verified evidence** — a retrieval hit becomes evidence only after its `source_id` resolves to an
`ingested` registry row whose sha256 equals the hit's; mismatches are dropped (`dropped_stale`) and
zero-query-overlap nearest neighbours are discarded (`filtered_unrelated`, ≥ 4-char distinctive-token
overlap), so the subsystem answers `no_matches` rather than fabricate relevance; (2) **derived store,
authoritative DB** — the LlamaIndex storage context is disposable (`rebuild` recreates it, generation
+ 1), `knowledgesource` in the one SQLite/Postgres authority records identity/hash/status, and ingest
commits the index write before the registry row so interrupted runs converge on the next run
(duplicate-run INSERT races collapse through the IntegrityError→UPDATE retry instead of failing the
run); (3) **local-first by default** — pinned `llama-index-core==0.14.25` (MIT, no LLM extras,
telemetry disabled in-process), hash embeddings by default, `sentence-transformers` only from an
existing local directory (a missing directory is `error[embedding]`, never a download), PDF only via
the already-declared `pypdf` extra; (4) **operations through existing boundaries** — CLI-only
(`index|search|status|rebuild|sources list|remove`, `--json`, `error[code]` + hint, exit 1, no stack
traces), no new API routes (the fail-closed route inventory stays untouched), no new UI.

**Alternatives rejected.** *Serve the raw top-k from the vector store* — rejected: pure vector search
always returns a nearest neighbour, so an unrelated document would be presented as evidence for a
niche query (the exact failure the mission forbids). *Reuse/extend `features/rag.py`* — rejected: it is
a per-user upload engine (Chroma + flashrank) without authorized-root registration, hash change
detection, incremental reindex, stale cleanup or versioned citations — the mission's gaps. *Hosted
embeddings / managed vector store* — rejected: violates local-first, adds keys and per-query cost.
*Expose an API route now* — rejected: each route must enter the fail-closed inventory with
hostile-state tests; V1's operator surface is the CLI behind existing authz.

**Consequences.** Precision is favoured over recall (paraphrases sharing no distinctive token are
dropped, visible as `filtered_unrelated`); per-project scoping and reranking are deferred; the hash
provider's scores are ordering signals, not calibrated probabilities. Recovery is uniform: any
store-level corruption ⇒ `nexus knowledge rebuild --yes`.

**Evidence.** `tests/unit/test_knowledge_retrieval_identity.py`,
`tests/unit/test_knowledge_retrieval_service.py`, `tests/unit/test_knowledge_retrieval_cli.py`,
`tests/integration/test_knowledge_retrieval_pipeline.py`,
`tests/architecture/test_knowledge_retrieval_boundaries.py` (law R22). Living view:
`docs/architecture/KNOWLEDGE_RETRIEVAL.md`; ADR 0012 records only the docs-enforcement
decision and links back here (behaviour authority = this entry).


### D-0031 — Opt-in LangSmith tracing: default-off, fail-closed, never fatal (task-274)

**Date recorded:** 2026-10-26 · **Status:** implemented (agent-authored record; owner review on the PR) · **Scope:** `observability/tracing.py`, `config/settings.py` (`tracing_*`), `cli.py::run_bot`, `scripts/langsmith_smoke.py`, `.github/workflows/langsmith-smoke.yml`

**Decision.** LangGraph/LangChain trace through the `LANGSMITH_*` environment variables,
so the runtime needs exactly one place that decides whether those traces leave the
process. That place is `observability/tracing.py`, and it ships with a set of
non-negotiable semantics: (1) **default off** — nothing is exported unless
`NEXUS_TRACING_ENABLED=true`, because enabling tracing exports user prompts to a
third party and the default must never do that silently; (2) **fail closed, never
fatal** — an enabled-but-incomplete configuration (no SDK, no key) degrades to a
typed, logged `TracingState` no-op and `bootstrap_tracing` swallows any unexpected
error, so a tracing failure can never break startup (the same rule
`observability/logging.py` follows); (3) **explicit egress surface** — the SDK
(`langsmith`) already ships with the core install (it is pulled in transitively by
`langgraph` → `langchain-core`), so there is no extra to install and no core import to
add; the bootstrap sets the `LANGSMITH_*` names on the active path only, so a partial
configuration cannot leave a half-enabled state and the switch governs *egress*, not
installation; (3a) **the switch is the sole authority** — `NEXUS_TRACING_ENABLED` is
the only thing that can turn tracing on (it has no `TRACING_ENABLED` fallback, unlike
the key/project/endpoint, so there is no accidental second switch), so every non-active
outcome *clears* the
SDK's enable flags (`LANGSMITH_TRACING`, `LANGCHAIN_TRACING_V2`, `LANGCHAIN_TRACING`,
`LANGCHAIN_HANDLER`) *and* forces the SDK's process-global override
(`langsmith._internal._context._GLOBAL_TRACING_ENABLED = False`), and the active path
clears the legacy `LANGCHAIN_*` flags and forces the override *on*: because the SDK
reads its env flags through a `lru_cache`, the override (checked before the env) is the
cache-independent switch that makes the outcome authoritative in both directions —
stopping a stale flag already in the process environment from smuggling egress past the
switch, and stopping a primed SDK from ignoring an enable; the override helper reports
whether it applied and the disabled path *warns* if the SDK attribute is gone (SDK
drift), rather than silently losing the fail-closed guarantee; (4) **safe diagnostics** —
the smoke reports an allow-listed
`sanitize_exception()` (exception class + optional status code) and never `str(exc)`,
because SDK/HTTP error text can embed the key, the URL and the payload; (5) **visible
evidence** — `scripts/langsmith_smoke.py` proves the key can accept a real
parent/child trace and fails *visible*: `RESULT=SKIPPED_NO_SECRET` (exit 0) when the
secret is absent, `RESULT=FAILED` (non-zero) when the endpoint refuses it, never a
fabricated pass; because `langsmith.Client` batches in the background, the smoke
registers the SDK's `tracing_error_callback` and flushes before trusting the result,
so an ingestion-time rejection fails the smoke instead of printing a false `RESULT=OK`.

**Alternatives rejected.** *Always-on tracing* — rejected: silent egress of prompt
text to a third party is the failure the switch exists to prevent. *Make tracing
fatal on misconfiguration* — rejected: observability must never be able to break a
request (the repository-wide rule). *Ship the SDK as a separate `tracing` extra* —
rejected as a false premise: `langsmith` is already a core transitive dependency
(`langgraph` → `langchain-core` requires `langsmith<1.0.0,>=0.14.9`), so a `tracing`
extra could never make the SDK "absent" in core and the core-absence proof
(`tests/unit/test_optional_extras.py`) correctly red-flagged it; the opt-in switch is
what gates egress, and the extra/leg were removed rather than papering over the leak.
*Keep the orphan `langsmith-connectivity-smoke-20261026.yml` registration*
— rejected: its branch was deleted, leaving a workflow with no source file; the
registration is retired (disabled) and replaced by a committed
`.github/workflows/langsmith-smoke.yml`. *Mock the SDK in tests* — rejected: the
enabled path asserts the real `langsmith` import and the real environment contract,
which is present on every leg.

**Consequences.** Tracing is observation only — `TracingState` must not gate business
logic. The smoke proves ingest, not correctness. A tracing-only LangSmith key is the
intended credential (such a key can write runs but not read projects/settings), so a
leaked key cannot read other tenants' data. No CI leg needs the secret except the
smoke job, which degrades to a visible skip without one.

**Evidence.** `tests/unit/test_tracing_bootstrap.py` (the four outcomes + never-fatal),
`tests/unit/test_optional_extras.py::test_tracing_bootstrap_exports_when_the_sdk_is_present`
(the real SDK path, provable on every leg because the SDK ships with core),
`scripts/langsmith_smoke.py` + the `langsmith-smoke` workflow run. Living view:
`docs/architecture/TRACING.md`.
### D-0035 — Storage has three products, capacity is a typed claim with a source, and a second storage seam is allowed only because neither existing one can carry a user asset (task-272, **PROPOSED**)

**Status: PROPOSED — not accepted.** This entry records an implemented and tested *adapter and
contract* plus the design direction behind them. The direction itself awaits owner review; per
`AGENTS.md` §7 a proposal is not an accepted decision, and no later wave may cite it as authority
until it is accepted.

**Context.** A source audit of `main` @ `04469ed` found: the Asset Library's blob store is a local
content-addressed directory with no cloud backend wired to it; Cloudflare R2 exists but is the
*maintenance* tier (database backups, heavy RAG documents) and is deliberately outside the user-file
path; `storage/unified_cloud.py` models Dropbox, pCloud and Internxt with **static environment
tokens** and publishes a `TOTAL_FREE_GB` that sums advertised free plans; pCloud/Internxt `get_usage`
return a hard-coded allocation with `used_bytes: 0`; Google Drive is reachable only through a
pre-configured `rclone` remote; OneDrive is absent; and no Neon Object Storage code existed although
Neon PostgreSQL is a supported database backend.

**Decision (four parts).**

1. **Three products, three boundaries.** (A) *Storage backends* for files Nagar owns; (B)
   *user-authorized drive connectors* for accounts the user connects (per-user OAuth, durable
   ownership, least-privilege scopes); (C) *user-installable capability extensions*. An OAuth
   connection grants no right to execute third-party code, and no layer may be described using
   another layer's evidence. Recorded in `architecture/DATA_AND_STORAGE.md` §7.
2. **A new seam, justified rather than convenient.** `storage/object_store.py` is the typed contract
   for immutable content-addressed blobs. The two existing seams cannot carry it:
   `StorageProvider` is path-based with no checksum/idempotency/capacity semantics, and
   `BlobStore` is a filesystem *staging* contract. Neither existing seam is replaced or rewired:
   R2 keeps its backup/RAG routing, and the Asset Library keeps its staging path until an explicit
   composition step exists (law R22 keeps that one-way).
3. **Capacity is a typed claim.** `CapacityReport` requires a source and an aware timestamp, and
   distinguishes `AUTHORITATIVE` / `ADVERTISED` / `UNKNOWN`; only authoritative quota+usage yields
   `verified_remaining_bytes`; an `UNKNOWN` report cannot carry numbers; unique and replicated bytes
   are separate fields; deletion is not reclamation where the provider soft-deletes (Neon does).
   This supersedes the "sum of free tiers" model in `storage/unified_cloud.py` **for the user-asset
   path only** — that module's legacy behaviour is left untouched in this wave so existing
   deployments do not change silently.
4. **Neon Object Storage is a backend, verified from its documentation before implementation.** The
   adapter targets the documented branch endpoint (`https://br-….storage.c-<N>.<region>.aws.neon.tech`),
   path-style + SigV4, lazy `boto3`, bounded retry, typed non-retry of authorization failures, and
   soft-delete-aware accounting. It is **feature-gated**: an incomplete environment returns `None`
   and the local backend remains the default.

**Evidence.** `tests/unit/test_object_store_contract.py` (33 tests over two independent
implementations), `tests/unit/test_neon_object_storage.py` (29 tests against an injected fake S3
client), `tests/architecture/test_storage_backend_boundary.py` (10 laws). Live provider round-trip:
**BLOCKED** — no Neon Object Storage credential exists in the implementation environment; mocks are
not live evidence. `docs/architecture/DATA_AND_STORAGE.md` §7.3 is the operative policy text.

**Rejected.** (a) Reusing `unified_cloud` as the user-asset path — its routing is round-robin over
static tokens and its capacity numbers are advertised, not measured; (b) implementing the four drive
connectors as S3 buckets — they are OAuth'd user accounts with per-provider quota and error
semantics; (c) reporting a single "total available" across backends — that is the exact arithmetic
that produced the previous fiction; (d) making Neon the default backend before a live round-trip —
an unverified default is an outage waiting for a deploy; (e) replacing the Principal model with Neon
Auth because storage is Neon-hosted — identity and storage are independent products.

**Limits.** No per-user OAuth connector, no quota API integration, no placement/fallback engine, no
R2 user-asset wiring, no UI, no installable extension runtime. Those are Waves 2–6 in
`architecture/DATA_AND_STORAGE.md` §7.7, each with its own claim.

**D-0032 amendment (2026-10-22, PR #244 independent review).** The review found the contract's
*prefix* and *integrity* semantics were conventions rather than law, so two adapters disagreed and a
documentation claim outran the code. The status stays **PROPOSED**; the following are corrections to
the proposal, not new decisions:

1. **`namespace` is contract.** Each store declares its root key prefix; `list_keys(prefix=...)`
   filters the same absolute keys that `head`/`open_bytes` accept, defaults to `namespace`, and
   refuses a prefix outside it. Neon previously prepended `nagar/assets` internally while the local
   and in-memory stores filtered relative keys, so the *same call* meant different things per backend.
2. **Integrity is claimed only where measured.** `head` reports recorded metadata and never verifies
   bytes; `verify_bytes` re-reads and hashes; `PutResult.content_verified` is `True` only after a real
   byte check, and `put_stream(verify_existing=True)` makes a dedupe safe. The earlier wording
   ("post-upload verification") is narrowed in code, docs and the PR body.
3. **Environment sourcing is explicit.** The region is never taken from `AWS_REGION`; the endpoint is
   parsed by authority so look-alike hosts, embedded credentials, paths and non-443 ports are refused.

**D-0032 amendment 2 (2026-10-22, PR #244 round-2 review).** Still **PROPOSED**. Three corrections:

1. **Ownership is a segment boundary, not a string prefix.** `nagar/assets` does not own
   `nagar/assets-other/…`. Every key operation now proves membership before any provider request (a
   foreign key raises `InvalidObjectKey` instead of reading as "absent"), and `list_keys` /
   `measure_namespace` exclude siblings *after* the provider returns them, because `list_objects_v2`
   matches prefixes literally. One shared rule (`is_within_namespace`) serves both backends. A root
   namespace (`""`) must be opted into explicitly; it is never inherited from a missing variable.
2. **Local reads stream.** `iter_chunks` reads through the filesystem boundary chunk by chunk with an
   incremental digest, and `open_bytes(max_bytes=…)` enforces its bound while reading. Previously both
   materialized the whole object first, so the documented bound did not exist.
3. **Two identities, not one.** `verify_bytes` compares against the digest encoded in the
   content-addressed key *and* the recorded metadata, and raises `IntegrityMismatch` when they
   disagree — so rewriting bytes and metadata together while keeping the key no longer passes. The
   existing corruption tests (bytes changed, metadata untouched) are unchanged and still pass.

Evidence: `tests/unit/test_object_store_contract.py` (47), `tests/unit/test_neon_object_storage.py`
(48), `tests/architecture/test_storage_backend_boundary.py` (14). Still **no live provider round-trip**
— BLOCKED on an operator-provisioned branch, bucket and scoped credential.
### D-0032 — The Creative Intelligence Plane gets its own typed intermediate representation, content-addressed like a compiler IR, and is forbidden from executing

*Problem.* Verified on `main` @ `e5b326b`: `creative/` has no `Strategy`
abstraction (the only `strategy` hit in `src/` is provider routing in
`llm/litellm_provider.py`), no `Recipe` type, no semantic diff, and no
authoring-level creative IR. `creative/rendering/ir.py` is shaped like an FFmpeg
lane (`LaneOp` → filtergraph); `creative/studio/models.py` `Project`/`Timeline`
is execution state the bus mutates. Neither can express "a hook, a subject, a
call to action, fast paced, premium". On the unmerged spine lineage (PR #126) a
keyword table maps five phrases onto five registry operations, and nothing models
the piece itself. The consequence is structural, not cosmetic: with no typed
representation of a creative work there is nothing for a strategy to produce,
nothing for a compiler to consume, nothing for a semantic revision to edit, and
nothing for a diff to compare — so every one of those capabilities would have to
be rebuilt from free text on every request.

*Decision.*
1. **A new package, `creative/intelligence/`, owns `INTENT → UNDERSTANDING →
   STRATEGY → TYPED CREATIVE IR → COMPILATION → EXECUTABLE PLAN` and stops
   there.** It never executes. No `subprocess`, no file or network I/O, no
   database, no event loop, and no `CommandBus`/`PlanTransaction`/`undo` symbol
   anywhere in the package. Each rule is an AST-level architecture test, not a
   comment. This keeps execution authority with the Canonical Creative Execution
   Substrate and makes a second transaction engine unbuildable here by accident.
2. **`CreativeWork` is the one exchange type, and every concept in it is
   justified by an existing capability operation** (52 operations across the six
   pack manifests). Two concepts have no precedent and are the reason the slice
   exists: `SemanticRole` (why an element is present, which is what makes "keep
   the rhythm but change the feeling" addressable) and `Constraint` (a user
   requirement that survives compilation and can be *checked*). All five
   constraint kinds are decidable against the IR itself, so a constraint is a
   predicate rather than a comment.
3. **Identity is content-addressed.** Every id is the SHA-256 of the element's
   semantic payload plus the identities it refers to, so a document is a Merkle
   tree. This buys four properties at once: byte-identical ids for the same
   input (no `uuid4` in the identity path, asserted at AST level), subtree-local
   diffs, subtree-local revisions, and self-verification through
   `verify_identity()`. Rejected: UUID identities (they churn on every rebuild,
   so no diff or cache downstream survives a recompile) and whole-document
   hashing (it would make "what changed" a text diff again).
4. **No floats in the IR.** Time is integer microseconds; normalised quantities
   are integer per-mille; signed continuous parameters are integer milli-units
   (`+1.5` EV is `1500`). Rejected: floats, because IEEE-754 repr drift is the
   easiest way to make a "deterministic" hash platform-dependent.
5. **Tracks are layout, not authoring.** An authored document carries
   `layout=()`; the normaliser allocates tracks and the result must then be
   complete, single-assigned and non-overlapping. Rejected: authoring tracks
   directly, which would bake one NLE's structure into creative intent and
   freeze every future backend to it.
6. **Two gates, deliberately different.** `assert_valid()` reports *every*
   structural problem at once and runs on unsealed documents; `seal()` resolves
   references while assigning identity and fails fast on a dangling one. The
   method is not called `validate` because pydantic's `BaseModel.validate` is a
   classmethod and shadowing it would break Liskov substitution — a defect mypy
   caught during this slice and a test now pins.

*Rejected alternatives.* Extending `creative/studio/models.py` `Project` into an
authoring IR (it is the bus's mutable execution state, owned by another
substrate; merging the two would couple creative intent to execution state and
cross an exclusive zone). Reusing `creative/rendering/ir.py` as the authoring
surface (it is FFmpeg-lane shaped; authoring against it would push filtergraph
concerns upstream). Writing the IR on the spine lineage (that zone is
exclusively claimed by the open PR #126 / #127 lineage; this slice is disjoint
from it by construction and imports nothing from it). Shipping the compiler in
the same slice (rejected as scope: an IR with no consumer is unproven, but a
mega-PR that lands IR + compiler + semantics cannot be audited — an
honest-scope architecture test records the compiler's absence so its arrival is
a deliberate, visible change).

*Evidence.* 101 new tests green (`tests/unit/test_creative_ir.py` 54,
`tests/unit/test_creative_ir_determinism.py` 20,
`tests/architecture/test_creative_intelligence_boundary.py` 27); full
architecture suite 125 → 152 with zero regression; creative unit selection
603 → 677 passed with the same 24 pre-existing environmental failures
(`imageio_ffmpeg` / `ffmpeg` absent in the sandbox). `ruff check` and
`ruff format --check` clean; `mypy src/nexus_ai_agent/creative/intelligence`
clean under the repository's strict config. Determinism verified across three
`PYTHONHASHSEED` values in fresh interpreters.

*Honest limits.* Nothing outside the plane constructs a `CreativeWork` yet: this
slice is a foundation and is **not reachable from any user command**. The
semantic layer, the deterministic compiler, semantic revision, creative diff and
reference → recipe are all unbuilt. `CreativeBrief.semantic_intents` is the
declared input for the semantic layer; `unresolved_intents` exists so an
instruction nothing could honour is a recorded gap rather than a silent
disappearance.

### D-0033 — Creative semantics turns phrases into bounds and refuses to resolve a collision; the compiler is deferred on a measured capability gap

*Problem.* D-0032 gave the plane a typed IR whose `Constraint` values are
checkable, but nothing produced them. `CreativeBrief.semantic_intents` held the
words a user actually said — "cinematic", "fast paced", "premium", "dramatic
reveal" — as strings, and a string requirement is unfalsifiable: a plan can
ignore it and nothing notices. Separately, the obvious next slice (the
deterministic compiler) had to be assessed before being started.

*Decision.*
1. **A recognised phrase becomes a typed constraint with a number in it.**
   "Fast paced" becomes `PacingConstraint(max_scene_duration_us=3_000_000)`.
   `PacingConstraint` is added to the IR as the sixth constraint kind because
   pacing had no shape at all: `TimingConstraint` binds one named scene, and
   "no scene longer than X" is a different statement. Like the other five kinds
   it is decidable against the IR itself.
2. **The lexicon is built through the normaliser, not written against it.**
   `_SURFACE_FORMS` holds phrases as a person types them; `LEXICON` is produced
   by running every key through `normalize_phrase` (NFKC, case fold, ZWNJ
   removed, Persian and Arabic digits mapped, punctuation dropped, whitespace
   collapsed). Two keys that normalise onto the same key with different meanings
   raise at import time. This is not tidiness: two lexicon entries in this
   package were written with a ZWNJ and with Persian digits, which the normaliser
   strips, making both entries **silently unreachable** — invisible in review,
   caught only by a test that asserts every key equals its own normalisation.
3. **Collisions are arithmetic, not a catalogue of known bad pairs.** Duration
   bands on one target whose strongest floor exceeds their weakest ceiling are
   unsatisfiable; emphasis shares are permille of one total, so distinct roles
   demanding more than 1000 permille between them are unsatisfiable whatever the
   document looks like. Both are decided on the numbers, so a new phrase that
   contradicts an old one is caught without being taught the pair. The resolver
   reports and raises; it never picks a winner, because choosing silently is the
   failure this plane exists to prevent.
4. **Style targets are declared, not applied.** A directive states where the
   style axes should move; the resolution returns them for the strategy layer to
   place. `apply_semantics` never changes a layer identity, and a test asserts
   that. A lexicon has no basis for deciding *which* layers a look lands on.
5. **`apply_semantics` is idempotent by construction.** Derived constraints are
   content-addressed, so re-deriving them from an unchanged brief reproduces the
   same identities and de-duplication removes them. A revision loop calls this on
   every pass, so doubling the requirements was not an acceptable risk.
6. **The compiler is deferred on evidence, not caution.** Verified on `main` @
   `e5b326b`: no capability assembles a general timeline. `slideshow.compose`
   rejects non-image assets ("'assets' must contain image evidence only") and the
   bus registry exposes exactly five operations — `media.play`, `media.pause`,
   `timeline.mark`, `timeline.split_at_playhead`, `system.undo` — none of which
   places a clip. Lowering an arbitrary `CreativeWork` today would require
   inventing operation ids the registry does not expose, producing a plan the bus
   could not run: a false green. Unblocked by a timeline-assembly capability, or
   by scoping the first lowering to the image-only subset that really does
   compile to `slideshow.compose`. Recorded as `deferred_by_this_wave` on the
   `task-225` board claim.

*Rejected alternatives.* A per-phrase conditional chain in the resolver (the
vocabulary would stop being reviewable data). Silently preferring the stricter
of two conflicting bands (the system would then do something other than what was
asked and report success). Rewriting layer styles during resolution (creative
placement is a strategy decision). Shipping the compiler against invented
operations (a plan the bus cannot execute is worse than no plan).

*Defects the gates caught in this slice, all fixed here.* Two unreachable lexicon
entries (ZWNJ and Persian digits, decision 2). `TimingConstraint` could not
express a floor alone — `max_us` was required — so "at least a minute" was
inexpressible; both bounds are now optional with a validator requiring at least
one, and `_evaluate_timing` and `detect_collisions` treat `0` as unbounded.
`_evaluate_pacing` returned only its first violation, contradicting the plane's
own "report every problem" contract. The public-surface gate excluded submodules
by hardcoded list, which broke when `semantics` arrived; it now excludes them by
rule. The board correctly refused two active claims on
`src/nexus_ai_agent/creative/intelligence/`, so `task-224` was released to
`task-225`, which now carries both PRs' scope.

*Evidence.* 147 plane tests green (54 IR, 20 determinism, 41 semantics, 32
architecture boundary). Full `tests/architecture` 152 → 157 with zero regression
(the five parametrized boundary rules each gained the new module). `tests/unit/test_agent_board.py` 18 passed and
`tests/unit/test_docs_integrity.py` 59 passed. `ruff check`,
`ruff format --check` and `mypy src/nexus_ai_agent/creative/intelligence` clean.
The falsifiability test asserts the reference document violates three of the four
intents it declares, and a second test shows that fixing the named scene clears
that specific violation.

*Honest limits.* The lexicon covers 51 surface forms across 10 meanings; anything
outside it is declared unresolved, which is the designed behaviour and not a
silent failure. No LLM resolver exists — the port for one is the phrase list
itself. Nothing outside the plane constructs a `CreativeWork`, so the plane
remains unreachable from any user command.

### D-0034 — Semantic diff and semantic revision are compiler-style transforms over sealed creative nodes, never free mutation

*Problem.* After D-0032 and D-0033 the plane could model and constrain a
`CreativeWork`, but it still could not answer two core questions deterministically:
(1) *what changed, semantically, between version A and version B?* and (2) *how
do we apply a requested edit without falling back to ad-hoc dict mutation,
string replacement or array-position guessing?* Without a typed diff, review of a
creative edit collapses back to changed fields. Without a typed revision
contract, the first caller to "shorten the reveal" or "change the CTA text"
would be forced to mutate opaque JSON and infer identity from positions — the
opposite of the plane's Merkle design.

*Decision.*
1. **Diff and revision are first-class plane contracts, not helper utilities.**
   `diff_works(before, after)` emits a `WorkDiff` containing an IR delta and a
   semantic diff. `apply_revision(work, intent)` emits a `RevisionResult`
   containing the new sealed work, affected nodes, the same IR delta structure
   and the semantic diff between source and result.
2. **Diff matches by explicit lineage and stable semantic signatures, never by
   array position.** A caller may provide `DiffLineage` pairs when a node is
   expected to keep meaning while receiving a new content-addressed id. Absent an
   explicit pair, the diff matches by stable semantic signatures inside a node
   kind and reports additions/removals/modifications explicitly. Unchanged
   subtrees are pruned at the root-id or child-id level in O(1).
3. **Revision targets are explicit addresses or explicit role contracts; if that
   is not enough, fail closed.** `NodeTarget` addresses a live node id directly.
   `SceneRoleTarget` may use a narrative role plus an optional label
   disambiguator. If multiple scenes still match, `RevisionAmbiguityError` is
   raised; the plane never guesses from ordering, string similarity or timing.
4. **Revisions are typed transforms over typed nodes.** The accepted edits are
   only those the IR can actually express: scene timing, scene metadata,
   constraint timing/pacing/quality, layer text, transition intent, audio intent
   and effect intent. Each transform rebuilds the containing structure, reseals
   it and then re-runs the plane's own validators. Rejected: free dict mutation,
   arbitrary JSON patches and textual replacement across canonical JSON.
5. **Merkle locality is a hard invariant, not a hopeful property.** Sealing now
   preserves authored order while excluding layout-only `track_id` assignment
   from layer semantic identity. That keeps track allocation out of authored
   meaning while still letting actual effect-order changes rewrite identity. The
   result is the locality revision needs: unrelated subtrees keep byte-identical
   ids after an edit.
6. **Semantic reapplication must replace stale resolution, not accumulate it.**
   `apply_semantics()` now overwrites `brief.unresolved_intents` with the current
   resolution result. A revision pass therefore does not carry old unresolved
   phrases forward after the brief changed.
7. **Structural validation and quality requirements are separate gates.**
   `QualityConstraint.max_duration_us` is treated as a checkable requirement, not
   as a structural IR-shape error, so revision and diff can preserve and compare
   the authored intent before constraint evaluation decides whether it is met.

*Rejected alternatives.* String-replacing in canonical JSON (not typed, not
local, impossible to authorise correctly). Editing free dicts in place (breaks
validation, makes identity churn invisible and crosses the model boundary).
Silently picking the first role match on ambiguity (creates hidden, unauditable
scene swaps). Treating array index, timestamp or track number as semantic
identity (breaks Merkle locality the moment layout changes). Emitting only field
names from diff (reviewers need meaning, not implementation trivia).

*Defects the gates caught in this slice, all fixed here.* `Layer.semantics`
carried `track_id`, so layout reassignment rewrote authored identity; it is now
excluded from the sealed semantic payload and a determinism test pins that.
Scene/layer/track resealing originally sorted children, which weakens locality
for authored order; sealing now preserves order and a regression pins effect
stack order as semantic. `apply_semantics()` used to union unresolved phrases,
which preserved stale failures after a later successful pass. `QualityConstraint`
`max_duration_us` was being treated as a structural validation error instead of a
constraint violation. The creative-intelligence boundary test also hardcoded its
submodule allowlist and was updated to resolve fully-qualified imports by rule.

*Evidence.* 177 plane tests green: `tests/unit/test_creative_ir.py` 55,
`tests/unit/test_creative_ir_determinism.py` 21,
`tests/unit/test_creative_semantics.py` 42,
`tests/unit/test_creative_diff.py` 4,
`tests/unit/test_creative_revision.py` 11,
`tests/architecture/test_creative_intelligence_boundary.py` 44. Full
`tests/architecture` 169 passed. `tests/unit/test_agent_board.py` 18 passed and
`tests/unit/test_docs_integrity.py` 59 passed. `ruff check`,
`ruff format --check` and `mypy src/nexus_ai_agent/creative/intelligence`
clean. Determinism is proven in fresh interpreters under
`PYTHONHASHSEED=0,1,12345,999` for resulting work id, revision id, canonical JSON
and diff digest. Three temporary mutation probes were killed by the targeted
regression tests and then reverted: removing transition lineage normalisation
breaks `test_an_edited_scene_does_not_report_adjacent_transitions_as_modified`,
silently resolving an ambiguous role target breaks
`test_ambiguous_role_target_fails_closed`, and making layer retiming a no-op
breaks `test_scene_duration_revision_is_typed_and_deterministic`.

*Honest limits.* The plane can now diff and revise only the typed concepts it
already models. It still does not compile to an executable plan, does not decide
where a style target should land, does not infer ambiguous intent with an LLM,
and remains unreachable from any user command because nothing outside the plane
constructs a `CreativeWork` yet.


### D-0036 — A creative request's media is immutable once admitted: the digest joins the payload, the surface stages privately, and the worker re-measures before any engine (task-nagar-workspace-redelivery-01)

*Status:* ACCEPTED · *Date:* 2026-11-01

**Context.** The Telegram creative surface
(`src/nexus_ai_agent/bot/creative_surface.py`) derived one workspace *directory*
from the logical idempotency key (`creative:{user}:{chat}:{message}`) and, on
every delivery, ran `shutil.rmtree(workspace)` **before** calling
`JobQueuePort.enqueue`. The queue's `UNIQUE(idempotency_key)` and its
`CreativeRequestConflictError` guard therefore could not help: the surface had
already replaced (or deleted) the bytes behind a payload that a *pending* durable
row still pointed at. `CreativeRenderPayload` carried no content identity, so two
deliveries that differed only by media produced a byte-identical payload and the
queue reported a harmless duplicate. Three failure modes were reproduced against
the real queue, real SQLite and a real filesystem before any change was written:
silent substitution under the original job id, total loss of an admitted job's
input after an interrupted redelivery, and a write through a pre-planted symlink
outside `creative_temp_dir`.

**Decision.** The *logical request* stays the Telegram message identity; the
*bytes* become a separate, verified attribute.

1. `CreativeRenderPayload.input_sha256` carries the digest of the staged input,
   normalized to bare lowercase hex, valid only when `input_path` is set. It is
   evidence of content identity — never permission, authority or a lifecycle
   opt-in — and `extra="forbid"` is preserved.
2. Because `request_identity()` hashes the whole canonical payload, the digest
   joins the request fingerprint: the same key with different media is a
   *changed request* and the existing creative conflict guard refuses it. No new
   queue, no second authority, no change to queue semantics.
3. The surface downloads into a private per-delivery `staging_*` directory
   (owner-only, and deliberately outside the `creative_` workspace prefix so it
   can never masquerade as a job workspace), measures the **actual** bytes,
   enforces the size limit against that measurement, and publishes with
   `os.link` — an atomic **no-clobber** primitive — to a content-addressed name
   `input-<sha256>.<ext>`. `os.replace` is never used on an input. An existing
   destination is reused only after `lstat` proves it is a regular non-symlink
   file whose bytes hash to the same digest.
4. The surface never recursively deletes a workspace. Cleanup ownership is the
   staging directory this delivery created; after publication the hard link keeps
   the admitted input alive even if staging is removed. The post-publication
   workspace reaper in `bot/app.py` keeps its existing, single role.
5. The worker re-measures: `_guarded_input` inspects the **link itself** with
   `lstat` before resolving (a symlink pointing at a regular file inside the
   workspace would otherwise be laundered by `resolve()`), opens with
   `O_NOFOLLOW`, and refuses any digest mismatch as typed
   `input_integrity` **before** FFmpeg, a transcriber or an OTIO writer is
   constructed.

**Legacy rows.** `nagar/creative/handoff.py` is a second producer of
media-bearing payloads and is the canonical free-text path, so it now measures
and supplies the digest rather than being left to fail. Any payload that still
has no digest — a row durably written before this change — is refused with
`input_integrity` and requires operator reconciliation. It is never executed as
if it had been verified, and no claim is made that existing rows were migrated.

**Rejected.** A delivery-scoped workspace name (destroys duplicate collapsing);
content-addressed *identity* (conflates "which request" with "which bytes"); an
atomic reservation on `JobQueuePort` (a second durable authority); `os.replace`
publication (overwrites a live input); a new global garbage collector (out of
scope, and an unreferenced immutable directory is strictly preferable to deleting
another job's input).

**Consequence.** A repeated Telegram message can no longer overwrite, delete,
substitute or redirect the input of an already-admitted creative job. Two
limitations are recorded rather than hidden: a crash between publication and
enqueue leaves at worst one orphaned `staging_*` / immutable input directory (no
reaper is added here), and the digest is a content *witness*, not encryption — it
proves the bytes are the admitted bytes, not that they are safe to decode.

**Post-acceptance hardening (2026-11-03, mission `NEXUS-MASTER-CLOSURE-2026-11-03`).**
An adversarial re-audit of this boundary found two residual gaps and closed them as
code, each with a failing-first regression and a mutation probe (campaign now 12/12):

- **Workspace-node substitution.** `_guarded_workspace` resolved the workspace path
  before inspecting it, so a symlink planted *after* admission (`creative_job` →
  `creative_victim`, both inside the trusted root and both carrying the reserved
  prefix) was laundered by `resolve()` into the victim directory and the render wrote
  `output.mp4` there — the same cross-job redirection class as point 5, but on the
  *workspace* rather than the input. The worker now `lstat`s the raw workspace node
  and refuses a symlink before resolving, mirroring `_guarded_input`; the surface's
  own check cannot be inherited because the queue row is durable and the two ends run
  in different processes.
- **Unrepaired private-directory mode.** `mkdir(mode=0o700, exist_ok=True)` applies
  the mode only when it *creates* the directory, so a root or workspace that already
  existed at a looser mode (older deployment, wider umask, restored volume) stayed
  world-readable while the code believed it had asked for `0o700`. `_ensure_private_directory`
  now repairs an existing node it owns to `0o700` and re-`stat`s to confirm the applied
  mode; a node that is not a directory, is a symlink, or is owned by another principal
  is refused rather than `chmod`'d.

The documented limitation stands: the digest is a content witness, and a TOCTOU window
between the worker's re-measure and FFmpeg opening the path is accepted because the
workspace is owner-only and the path is never redirected through a link.

## D-0037 — A project revision is an immutable, content-addressed snapshot and the head is a compare-and-swap pointer; durability records what the CommandBus already accepted (task-282)

**Date:** 2026-11-04 · **Status:** accepted · **Task:** `task-282-durable-project-state-lifecycle`

**Context.** The Studio `Project` state (`creative/studio/models.py`) carries a
derived `state_hash` and a monotonic `state_revision` owned by the `CommandBus`,
but Wave 1 kept it **in memory only**: a process restart lost the project and its
revision history, so no creative lineage could be rebuilt across a restart. The
gap was real, not cosmetic — the CommandBus applied commands atomically yet
nothing durable recorded the accepted state.

**Decision.** Add one durable record for the Studio project/revision lifecycle,
reusing the repository's **single** storage schema (`storage/models.py`) and
engine (`storage/db.py`):

- A **revision** is the canonical serialization of the `Project`
  (`creative/studio/persistence.py::canonical_state_bytes`) and its identity is
  the content address `sha256:<hex>` of those bytes. The revision row is
  **immutable** (the content hash is the primary key), so identical state cannot
  be stored twice and history cannot be rewritten.
- The per-project **head** row is the single mutable pointer, advanced with an
  optimistic **compare-and-swap** on `revision_id`. Two concurrent writers race
  one conditional `UPDATE`; exactly one wins and the loser gets a typed
  `RevisionConflict` with the head untouched. A benign race committing the *same*
  state is idempotent success.
- `AppProject` stays the canonical project identity; the durable store builds no
  second engine, queue, renderer, verifier or provenance/passport ledger. The
  `CommandBus` stays the single write authority — durability only records what
  the bus already accepted (`creative/project_state/lifecycle.py`).

**Rejected alternatives.** (a) Reusing the `AppProject` row to hold the whole
state — rejected: it would make a content-addressed snapshot mutable and lose the
CAS. (b) A filesystem/JSON sidecar per project — rejected: a second store with no
transactional CAS and no cross-process arbiter. (c) Last-writer-wins commits —
rejected: they silently discard a concurrent writer's accepted revision.

**Evidence.** `tests/unit/test_durable_project_state.py` (content addressing,
immutability, CAS conflict, idempotent replay, cross-project refusal),
`tests/integration/test_durable_project_restart.py` (a real OS process commits; a
fresh store rebuilds the identical id/hash/state),
`tests/integration/test_durable_project_concurrency.py` (real interleaving +
atomic rollback), `tests/architecture/test_durable_project_state_boundary.py`
(no parallel authority, single schema site), and the mutation campaign
`scripts/durable_project_state_mutations.py`. Migration `20261104dpstate`;
architecture page `docs/architecture/DURABLE_PROJECT_STATE.md`.

## D-0038 — A published creative artifact is bound to the exact admitted revision; the durable bytes are re-measured at bind and re-verified on read (task-282 Slice 2)

**Date:** 2026-11-07 · **Status:** accepted · **Task:** `task-282-slice-2-artifact-assetversion-binding`

**Context.** D-0037 made a project revision durable and pinned a job to it
(Slice 1), but nothing durably linked a **published artifact** to the revision
that produced it, and nothing proved on read that the artifact's bytes still
matched. A caller following a render artifact could not resolve the advertised
artifact→revision→asset-version chain, and a replaced artifact was
indistinguishable from the original.

**Decision.** Add one durable, content-addressed binding row over the **same**
storage schema — no parallel artifact store, verifier, passport or provenance
authority:

- `projectartifactbinding.artifact_id` is the content address
  (`sha256:<64 hex>`) of the artifact bytes (primary key), so an identical
  artifact is the same row (idempotent replay) and its provenance can never be
  silently re-pointed. The **digest characters are validated** (a same-length
  non-hex value is refused), because such an id can never match a real file and
  would persist a permanently unverifiable binding.
- The binding records the **exact** `revision_id` the job was admitted against
  (never the project head, which may move after enqueue), an optional immutable
  `artifact_version_id` (Asset Library), and a 64-bit `size_bytes` (a published
  media artifact routinely exceeds the 32-bit `INTEGER` range; SQLite is already
  64-bit, so this only widens PostgreSQL — mirrors A-17).
- **Fail-closed everywhere.** At bind time the digest is **re-measured** from the
  artifact bytes (a stale reported digest is refused, closing the render→publish
  TOCTOU); the revision's own bytes are re-validated before any row is written;
  the read path (`verify_artifact`) re-measures the file and re-validates the
  revision, translating a missing/unreadable file and any storage failure into
  the typed `ArtifactBindingError` hierarchy (never a raw `OSError`). A pinned job
  whose artifact metadata is missing or malformed is refused
  (`artifact_binding_failed`), never returned as an unbound success.

**Rejected alternatives.** (a) Trusting the render-time digest — rejected: the
artifact can change between render and publish, so the binding would identify
bytes that no longer exist. (b) Requiring every binding to carry an
`AssetVersion` — rejected as a hard requirement: an artifact may legitimately not
be in the Asset Library; the link is recorded when the caller has it.

**Known residuals (honest).** (1) *Closed in this slice (P0, follow-up
commit).* The binding is now committed by the queue's **post-publication
`confirm` hook** — after the independent verification and the atomic
publication, and before the durable `COMPLETED` commit — never inside the
worker. `ArtifactPublication.confirm(payload, result)` is an optional async
seam; `creative_render` wires it to `creative_render_binding_confirm`, and the
worker's `_bind_published_artifact` now records only the *measured* binding
**intent** (never a durable row). The hook is fail-closed: a refusal (or crash)
fails the job retryably and retracts this attempt, so a rejected artifact can
never leave a durable binding behind, and a job can never be `COMPLETED` without
its binding. The digest is re-measured from the *published* bytes a second time
in the hook. **Fencing at the commit boundary:** ownership is re-read
immediately before the confirmation (`_owns_execution`), because the binding is
a durable side effect and the re-probe window between the pre-publication fence
read and the confirmation is the classic plain-filesystem fencing limit — an
attempt superseded during that window commits no provenance and reaches no
`COMPLETED` (it owns nothing). **Crash-consistency model (documented, not
claimed atomic):** if the process dies after the confirmation commits the
binding but before the durable `COMPLETED`, the row stays `verifying` with a
queue-owned heartbeat; startup recovery (`resume_pending`) supersedes its
fencing token and re-runs the job. The binding is append-only history of bytes
that WERE published — it is not deleted by the later failure — and the job is
never falsely `COMPLETED`. There is no cross-database atomic transaction between
the artifact-binding store and the queue: the honest guarantee is "no
`COMPLETED` without a binding", not "the binding exists iff the job completed".
(2) A canonical (schema 2) render is not yet *required* to carry a complete
revision pin — a canonical payload without a pin still executes and, because
`_bind_published_artifact` no-ops without a pin, publishes without an artifact
binding. Requiring the pin is a cross-slice change: the live IBPC vertical slice
(`nagar/ibpc/service.py`) and the cognition bridge both emit schema-2 payloads
with **no** revision concept (verified: zero `revision_id` in either producer),
and unpinned schema-2 payloads are enqueued across the canonical-execution
suites, so this remains the recorded follow-up that closes thread "Canonical
jobs skip provenance binding" rather than an enforcement in this slice.

**Evidence.** `tests/integration/test_durable_project_revision_pinning.py`
(bind/verify/idempotency/repoint refusal, non-hex digest refusal, missing-file
typed refusal, asset-version link, replay keeps stored metadata, binding follows
the admitted revision after a head move, schema-2 requires a pin, stale-digest
and missing-metadata refusals, and — for residual 1 — the worker records only an
intent while `creative_render_binding_confirm` commits it, the queue-level
end-to-end proofs: a verified+published pinned job commits its binding then
`COMPLETED`; a refused confirmation fails the job closed with no binding row and
its published bytes retracted; a superseded attempt commits no binding at the
commit boundary (fault-injected takeover in the re-probe window — pinned by a
binding-write counter, so the fence must refuse *before* the confirm hook runs,
distinct from a write-then-retract); a takeover landing *inside* the confirm
commit window retracts exactly its own row under the fencing token (F1);
token-scoped retraction that never deletes a successor's binding; a token-less
retraction is refused; the fencing token advances monotonically on re-bind; a
cross-job re-bind never seizes ownership (adversarial: two independent jobs, one
artifact, one revision — the second's bind is a no-op and its retraction removes
nothing); and a crash after the confirmation but before `COMPLETED` recovers
honestly (binding survives as history, job is not `COMPLETED`, recovery re-runs
and fails the job)), `tests/integration/test_artifact_binding_postgres_concurrency.py`
(the same fence across **real OS processes** on **PostgreSQL**: a cross-job bind
never seizes the row, only the owner's exact `(job_id, attempt)` retracts, and
two racing token advances never leave the lower token),
`tests/architecture/test_durable_project_state_boundary.py`
(single schema site, no parallel authority), and the mutation campaign
`scripts/durable_project_state_mutations.py` (29 mutants, incl. the queue confirm
gate, refusal-ignored, confirmation-fence-recheck, and the four F1
ownership-fence mutants: lost-CAS retraction removed, retraction not
token-scoped, re-bind token not monotonic, and the re-bind token advance not
job-scoped). Ownership is the `(job_id, attempt)` pair and cross-job idempotency
is defined on `(project_id, artifact_id)` — never the job. Migrations
`20261106artbind` (binding table) and `20261107bindfence` (the ownership-fence
`attempt` column, F1); architecture page
`docs/architecture/DURABLE_PROJECT_STATE.md`; boundary law R29 in
`docs/architecture/MODULE_MAP.md` §3.

## D-0039 — `cancel` refuses a not-yet-owned (pending) row: a typed refusal, never a dequeue (task-257)

**Date:** 2026-11-13 · **Status:** accepted · **Task:** `task-257-queued-cancel-semantics`

**Context.** The execution contract already made `cancel` **attempt-scoped**:
it carries the identity's fencing token and can only affect the attempt that
token names, an unbound identity holds no cancellation authority, and a stale
token is rejected at the queue's fenced CAS (D-0037 lineage; invariants I3/I4).
One case was implicit rather than stated: a row that was **never reserved**
(`pending`, `attempt = 0`) holds no attempt and therefore no fencing token. Two
readings were possible — a typed refusal (nothing to fence, return `False`) or a
dequeue of the unowned request — and the contract named neither.

**Decision.** A not-yet-owned (`pending`) row is a **typed refusal, not a
dequeue**. `cancel` returns `False` and mutates nothing, the same refusal a
terminal row receives; the contract never dequeues an unowned request. The
refusal is **idempotent** and leaves the row byte-for-byte intact (status
`pending`, `attempt = 0`), so the row's later, independent reservation is
unaffected and a subsequent `cancel` of *that* bound attempt behaves normally.
This is enforced by layered guards, all already present: the backend refuses an
unbound identity outright; a bound token must name a live attempt
(`expected_attempt >= 1` and `attempt == expected_attempt`); and the queue's
fenced CAS only resets `processing`/`verifying` rows.

**Rejected alternatives.** (a) Cancelling a pending row by deleting it — rejected:
cancellation must never destroy durable state or make a request vanish; a
business request is completed or failed, never silently dequeued, and deletion
would also break the single-authority law (only the queue's fenced CAS may
mutate a row's lifecycle). (b) Cancelling a pending row by resetting it in place
— rejected: the reset is a no-op for a row that is already `pending`, so it adds
authority surface (a bare `job_id` path) with no behaviour change.

**Evidence.** `tests/integration/test_execution_native_backend.py::test_cancel_never_owned_pending_row_is_a_typed_refusal`
(an unbound identity and a bound identity with a token the row never minted both
get `False`; the refusal is idempotent; the row is still exactly one `pending`
row with `attempt = 0`), alongside the standing cancel matrix
(`test_repeated_cancel_is_safe_and_idempotent`, `test_cancel_terminal_job_is_refused`,
`test_cancel_running_job_is_fenced_and_recoverable`,
`test_cancel_without_a_fencing_token_is_refused`). Architecture page
`docs/architecture/EXECUTION_CORE.md` §2 states the choice and names the test.

## D-0040 — BYOS lease authority is the proven `(lease_token, ETag)` pair

**Context.** A local or bundled lease has mutable bytes and can be replaced
between observation and refresh/release; an S3-compatible object adds conditional
writes whose response may be lost after the server has committed. An ETag is a
version fence, not proof that the caller owns that version. Local lease paths can
also be adversarial FIFOs, symlinks, or inode replacements (including ABA races).

**Decision.** The raw lease credential is never written to shared storage. Each
lease document stores only a domain-separated, one-way verifier binding the
project ID, lease ID, and random owner token. The driver's in-memory ownership
record and the caller's private recovery credential carry the raw token and the
exact ETag as a pair; refresh and release are permitted only when both still
prove the same current lease. `export_lease_credential(lease_id)` exports that
pair only after revalidating the shared document, so callers can persist it in
private storage if they need recovery across process restarts.

After restart, the public
`recover_owned_lease(project_id, lease_id, lease_token, expected_etag)` requires
both the secret token and a non-empty expected ETag. It accepts only an active
lease, compares the token-derived verifier and ETag with
`hmac.compare_digest`, and records ownership only after both proofs succeed.
An omitted ETag is not inferred from a remote read: that would let an
unauthenticated peer turn observation into deletion authority. The
`release_push_lease(expected_etag=None)` form remains convenient for the same
driver instance because it uses that instance's recorded token/ETag pair; a
peer with no such record is refused even if it can observe the lease.

Local lease file opens use `O_NONBLOCK` plus no-follow flags, then `fstat` the
opened descriptor and read only regular files. POSIX operation fails closed if
`O_NONBLOCK` is unavailable. FIFOs and other non-regular files are rejected
without reading or unlinking them. Stable-descriptor/inode checks fence symlink
and inode ABA swaps; any mismatch fails closed. For an ambiguous S3 conditional
PUT, the driver performs a lease GET and adopts the new ETag only if the stored
verifier proves the token generated for that exact refresh and the owner IDs
match. A prior version, another writer, or an unverifiable GET fails closed and
is never claimed.

**Rejected alternatives.** ETag-only ownership, unconditional release, reading a
FIFO before inspecting its type, deleting unexpected local entries, and treating
any post-error S3 object as the caller's write are all rejected because each can
turn observation or ambiguity into authority over another writer's lease.

## D-0041 — Wave 0 repository truth convergence and `CreativeGraph` P3 hardening

**Context.** Following the landings of PRs #350–#354 and #356–#360 on `main`
(`3ee52c4`), `.agents/board.json`, `OPERATION_TRUTH.json`, and the architecture
truth matrix still reflected pre-#351 baselines (`d6876ab3`), carried a stale
active claim for `task-330` (delivered in PR #337), and `provenance/graph.py`
lacked three defense-in-depth P3 checks: read-only URI backup opening during
`restore()`, refusal of epistemic promotion on terminal nodes/edges, and
`GRAPH032` parity between `revision_count` and `nexus_graph_chain`
`node_create`/`node_advance` transitions. Meanwhile, PR #355 (`feat(w4)`
including `adapters/durable_plan_dedupe.py`) remains open on GitHub and is not
yet merged into `main`.

**Decision.** Synchronized `.agents/board.json`, regenerated
`OPERATION_TRUTH.json` via `python -m nexus_ai_agent.nagar --docs`, updated
`NAGAR_ONE_TRUTH_MATRIX.md`, `PROVENANCE_LEDGER.md`, `MODULE_MAP.md` (adding
`R30`), and applied the three P3 hardening invariants to
`src/nexus_ai_agent/provenance/graph.py` with dedicated unit tests in
`tests/unit/test_creative_graph.py`. Open PR #355 is recorded truthfully as
`OPEN` rather than claimed merged.

**Evidence.** `tests/unit/test_creative_graph.py` (23/23),
`tests/unit/test_creative_graph_mutations.py` (17/17 killed),
`tests/architecture/test_repo_truth_consistency.py`,
`tests/unit/test_docs_integrity.py`, `scripts/check_board_integrity.py`, and
`python -m nexus_ai_agent.nagar --check`.


## D-0042 — GUM arithmetic corrections: the budget was under- and over-stated

**Context.** An audit of `creative/verification/` found five independent
arithmetic defects that each produced a confident wrong answer rather than a
refusal:

1. `_js_bin_contribution`'s predecessor skipped every bin where one histogram was
   empty, so two *disjoint* histograms — the maximally different case — scored
   `0.0` bits, and the scene-cut detector read a hard cut as no change at all.
2. `scene_cut_uncertainty` propagated sampling noise from the *before* histogram
   only. The after-histogram is a multinomial draw too, and on a short cut-in
   frame it is the noisier one, so the budget was understated exactly where the
   guard band matters.
3. `loudness_uncertainty` used the deviation of a *sample*, `sqrt(q^2/(12N))`,
   instead of the deviation of a *mean square*, `sqrt(q^2 M/(3N) + q^4/(180N))`.
   The sample form ignores the level: at -60 LUFS it overstated `u` by ~500x, and
   above -2.4 LUFS it understated it.
4. The chromophore condition number was `max/min` of `G^-1`'s entries. For
   `[[1, rho], [rho, 1]]` every entry of the inverse is `1/(1-rho^2)`, so it
   reported `1.0` for every `rho`; the sensitivity is `kappa_2 = (1+rho)/(1-rho)`
   of the Gramian (`19.0` at `rho = 0.9`).
5. `UncertaintyInput` validated pairwise Cauchy-Schwarz only, which is necessary
   but not sufficient: `[[1, -.6, -.6], [-.6, 1, -.6], [-.6, -.6, 1]]` has
   `lambda_min = -0.2` yet passed, and `g^T Sigma g` could go negative after
   construction.

**Decision.** Fixed the arithmetic (each with a test that fails on the old code
and a named AST mutant that keeps it fixed): every JS bin contributes its own
`0.5 p log2(p/m) + 0.5 q log2(q/m)`; both multinomial blocks are propagated as
`g^T diag(Sigma_P, Sigma_Q) g` with an optional `samples_per_histogram_after`;
the level-aware mean-square variance lives in the **dependency-free**
`verification/loudness.py` shared by the adapter and the admission gate;
`kappa_2` is read off the Gramian spectrum; and `UncertaintyInput` proves
positive semi-definiteness for `n >= 3` at construction (Gershgorin bound, then a
deterministic Jacobi spectrum) while `combine` clamps cancellation noise instead
of raising, because construction now owns the invariant. `W02`, `W11`, `W12`,
`W18` and `W19`–`W23` are the mutants that pin these decisions
(`tests/mutation/test_w11x_mutations.py`, **30/30 killed** after phase 3 added `W24`–`W30`).

**Consequence.** A singular-but-PSD covariance stays legal (identical inputs are
a legitimate degenerate case) and propagates to `u = 0`; a materially negative
eigenvalue is refused where the matrix enters, with `lambda_min` in the message.

## D-0043 — The perception admission gate is a plain-data port, bound at one composition root

**Context.** The perception pack must be pure (law R7): it may import only
`creative.packs`, `creative.studio` and `creative.temporal`. The admission gate
lives in `creative.verification` and needs the license lattice and the GUM
budget. Importing the gate inside `packs/runtime.py` broke
`tests/architecture/test_pack_substrate_does_not_cross_package_boundaries`, and
binding it at each call site duplicated the wiring with no proof the gate was
ever bound.

**Decision.** The gate's public surface is plain data — `gate_perception`,
`gate_loudness`, `gate_licenses`, `parse_regimes` map a context mapping to a
record mapping, with `admitted` strictly `True`/`False` (anything else is a wiring
defect and fails closed) — and the pack receives it as an injected callable
(`PerceptionGate`, a `TYPE_CHECKING`-free `Callable[[Mapping], Mapping]`). The
single binding site is the new composition root
`creative/production_runtime.py::build_production_registry`, used by the render
lane, the creative passport, the truth projection, `nagar/sources` and the CLI.
`build_runtime_registry` keeps its signature plus an optional
`perception_gate=`, and records `gate.outcome == "not_configured"` when no gate
is bound, so an ungated registry is honest instead of silently permissive. The
pack's three operations gate *before* emitting: a refused loudness assessment
publishes no gain and no `normalize_arguments`, and a refused marker command
publishes zero markers. `docs/architecture/MODULE_MAP.md` R31 is the law;
`tests/unit/test_perception_gate_runtime.py` is its enforcement (including an AST
check that no production caller builds an ungated registry).

**Consequence.** The license dimension is a *claim*: a caller that declares no
contributing sources makes no license claim (`outcome == "no_license_declared"`)
and the guard band still runs; a declared incompatible set refuses outright.

**Phase-3 addendum (2026-11-27).** The gate's *runtime* wiring had two holes that
the phase-2 policy tests could not see. First, `admitted is False` was treated as
the only refusal, so an unbound gate (`admitted is None`, `outcome ==
"not_configured"`) slipped through every handler — a violation of law R31. Every
handler now requires `admitted is True`; an unbound or abstained gate refuses.
Second, only `assess_loudness` called the gate for its measurement kind;
`mark_scene_cuts` and `mark_silences` checked the licence only. Both now call
`gate_perception(kind="scene_cut"|"silence")` and fail closed on
`ABSTAIN_INSUFFICIENT_EVIDENCE`, attaching the GUM telemetry (`combined_u`,
`expanded_U`, `nu_eff`, `decision`) to the refusal record. `silence_uncertainty`
propagates the level-aware mean-square variance with `q = 2/(2**bit_depth - 1)`
and a finite-window term, and expands a two-sided `coverage_probability` through
the normal quantile. `W24`–`W30` pin these decisions; the campaign is 30/30.

**Phase-3b addendum (2026-11-27) — measurement integrity (invariant 8).** The
runtime wiring was correct but the *inputs* were circular. `mark_silences` sent
`rms_db = evidence.noise_floor_db`, and `mark_scene_cuts` let the gate synthesise
histograms from `SceneCutEvidence.threshold`. Both are **detector configuration**,
not measurements: changing the threshold would have moved the estimate, and a
`PASS` would have restated the claim it was supposed to test. The fix is a data
contract, not a heuristic:

* `SilenceSpan` / `SilenceEvidence` carry optional `measured_rms_db` and
  `sample_count` (plus a real `sample_rate_hz`); `noise_floor_db` is passed to
  the gate only as the **decision threshold**. Without a measured level (or a
  positive sample count) `gate_silence` returns
  `ABSTAIN_INSUFFICIENT_EVIDENCE` with
  `refusal == "insufficient_evidence: missing_measured_rms_db"` (or
  `missing_sample_count`). `_mark_silences` publishes nothing.
* `SceneCutEvidence` carries optional normalised `hist_before` / `hist_after`
  (validated: equal bin count, finite, non-negative, sum to 1) and
  `sample_count_before` / `sample_count_after`. `gate_scene_cut` refuses without
  them (`insufficient_evidence: missing_frame_histograms`); it never calls the
  synthetic generator, which moved to `adapters.synthetic_scene_cut_histograms`
  and is documented as a test-only mathematical fixture.
* `W31`–`W34` pin the four new refusals; the campaign is 34/34. The falsifiability
  tests prove the *estimate* stays at the measured level when the detector
  threshold moves, and that two cuts with the same threshold but different frames
  get different JSD verdicts.

## 2026-11-30 — The Studio role-elevation key is not the Studio token (P0)

**Decision.** Role elevation on the Studio Workbench surface is opt-in and keyed by
a dedicated secret, `NEXUS_STUDIO_GATEWAY_ROLE_KEY`. The PR #378 scheme — an HMAC
over `f"{actor_id}:{role}"` whose key fell back to `NEXUS_DASHBOARD_TOKEN` — is
removed, not deprecated.

**Why.** The dashboard token is the credential every Studio client holds. Signing
role claims with it meant any client could mint `studio_admin`, and the payload
carried no audience, no expiry and no nonce, so one captured header worked forever.
A boundary whose key is issued to the parties it constrains is not a boundary.

**Who may hold the key.** Exactly one trusted gateway — a reverse proxy or identity
broker that authenticates humans before the Studio surface sees the request. Never a
browser, never an API client, never the same vault entry as the dashboard token. The
surface refuses to serve elevation if the key is shorter than 32 bytes, has fewer
than 16 distinct byte values, or equals any other configured secret
(`hmac.compare_digest`): it answers `503` with a stable `studio_role_gateway_key_*`
code rather than degrading to a weaker mode.

**If it leaks.** The blast radius is bounded by design: an assertion lives at most
300 s, is single-use (durable nonce ledger), is bound to one actor and one audience,
and is re-checked inside `BEGIN IMMEDIATE` against the ACTIVE actor row, so a leaked
key can only reach roles the directory already grants to actors that are still
active. Containment is immediate without a deploy: set those actors to `REVOKED`.

**Rotation.** Generate with `python -c "import secrets; print(secrets.token_urlsafe(32))"`;
update the gateway and the deployment environment together and restart (assertions
in flight fail closed within their 300 s window, which is the accepted cost of having
no second key slot). Unsetting the variable is always safe: the surface returns to
operator-only, where no request can be elevated at all.

**Evidence.** `tests/unit/test_studio_role_gateway.py` (real SQLite + real HMAC), the
#378 suite in `tests/unit/test_studio_workbench_api.py` (46 tests, rewritten to assert
the removal), mutants `A01`-`A23` of
`scripts/run_stage5_workbench_memory_mutations.py`, and
`docs/architecture/SECURITY.md` §5a.

## 2026-11-30 — The Workbench request may no longer name its own actor (PR #383 review)

**Decision.** `VerticalSliceRequest` loses `actor_id` and `actor_role`. The acting
principal is the server-bound actor (`NEXUS_STUDIO_CALLER_ACTOR_ID`, default
`studio-session`) or the actor named by a verified gateway assertion — nothing else.
The three request models on the surface are `strict`, `extra="forbid"` and `frozen`,
so a client that still sends the old fields receives `422` instead of having them
silently ignored. This is a **breaking API change** for any caller that sent them;
they were never load-bearing (a claim had to restate the server's answer), so no
deployment loses a capability it actually had.

**Why.** Review (Sourcery, 21 threads on PR #383) was right that "the body may claim a
role as long as it agrees" is a surface that has to be re-proven at every call site
forever. Deleting the fields deletes the obligation: there is one binding mechanism,
`resolve_caller_identity()`, and one place that decides it.

**What else the round changed.** Six refusals that were advisory became real:
the nonce ledger must live in an operator-configured durable file (no
temporary-directory default, `:memory:` refused, `503` otherwise); the clock, the
clock high-water mark, the validity window and the directory grant are read *after*
`BEGIN IMMEDIATE`, never before, and a clock wound backwards past the high-water mark
answers `503` rather than re-opening a pruned window; the acceptance and prune
predicates share one skew constant (retention is therefore `30 + 300 + 30 = 360 s`
from validation, derived in a test rather than asserted in prose); assertion segments
are decoded with a strict base64url decoder; re-provisioning a role can no longer
reactivate a `REVOKED` actor and a status write that matched no row raises instead of
reporting success; the grant is re-proven immediately before the passport is sealed,
so a mid-flight revocation refuses (`403`) or a vanished row `404`s with nothing
written; and the whole SQLite-touching resolution runs in a worker thread so one
worker's lock cannot stall another's event loop.

**Evidence.** `tests/unit/test_studio_role_gateway.py` (130 tests, including a real
contended write lock and a clock that proves it is sampled under that lock),
`tests/unit/test_studio_workbench_api.py` (46), mutants `A15`-`A23` added for exactly
these fixes (campaign 98/98), boundary law **R32** in
`docs/architecture/MODULE_MAP.md` §3, and `docs/architecture/SECURITY.md` §5a.

## 2026-12-03 — The Workbench answers 401 before it reads the body (PR #383 fix round 383-C)

**Decision.** On the Studio Workbench surface the response *order* is contractual:
a caller without valid credentials is answered `401` no matter how malformed the
body is; body validation (`400`/`422`) comes next; authorization (`403`) after
that; and a misconfiguration `503` also lands after the `401`. FastAPI parses the
request body before it solves dependencies, so `Depends(require_studio_caller)`
alone cannot guarantee this — an unauthenticated caller could provoke
`422 json_invalid` and learn the schema ahead of any credential check. The router
therefore builds its routes with `route_class=_AuthFirstRoute`, which runs the
*existing* `require_studio_caller` credential check ahead of any body read or
parse on every body-bearing POST route. No new identity mechanism, token, key,
header or principal store is introduced: this round changes the **order** of
checks, not **who the caller is**. The pre-check is side-effect free (it never
resolves the caller identity and never opens the gateway nonce store), the
dependency check stays as defence in depth, and the OpenAPI schema is
byte-identical (sha256 of the canonical JSON unchanged before/after).

**Why.** The hand mutant "move auth after body parsing" survived the entire
272-test studio suite, which proved the ordering was undocumented and unpinned;
and the owner's mandated order is 401 first, then 400/422, then 403.

**What the round changed.** `tests/unit/test_studio_workbench_api.py` gains the
`TestAuthFirstOrdering` class (33 tests, T1–T12: every route × credential
combination, byte-identical 422 bodies, the no-side-effect rule, the GET
regression, the OpenAPI advertisement and the route-enumeration pin); the
campaign script gains mutants `A24` (pre-check removed), `A25` (pre-check
resolves the identity instead of authenticating) and `A26` (one route left
outside the auth-first set), moving the Stage 5 Workbench + Memory campaign
from 98 to 101 probes; `docs/architecture/SECURITY.md` §5a gains the "Auth
first, then the body" law and `CREATIVE_STUDIO.md`/`MODULE_MAP.md` are synced
to the new counts (176 → 209 studio tests, 98/98 → 101/101).

**Evidence.** `tests/unit/test_studio_workbench_api.py::TestAuthFirstOrdering`
(suite now 79 tests; the two studio suites together 209 passed), mutants
`A24`-`A26` in `scripts/run_stage5_workbench_memory_mutations.py` (CI requires
101/101 `VALID_KILL`), the W1 reproduction (12/12 route × credential
combinations answered `422 json_invalid` on the unfixed head, `401/401/422/422`
in the mandated order after the fix), and
`docs/architecture/SECURITY.md` §5a.

## D-0044 — Koyeb readiness, queue durability, maintenance visibility, and Compose ownership

**Date:** 2026-12-02. **Status:** accepted operational correction; owner decision pending on scheduled backup policy.

**Decision.** Koyeb's manifest health check is `/readyz`, which reports database and bot-startup readiness (200 when ready, 503 with a failure reason); `/healthz` remains DB-free liveness only. A failed readiness probe keeps an instance out of ready traffic and may trigger platform health-policy replacement/restart, but restarting cannot cure a persistent database outage. PostgreSQL durability covers the records and checkpoints configured to use it, not the SQLite execution queue at `<db>.jobs.sqlite3` or its local `.artifacts` directory; those files remain ephemeral on Koyeb. The scheduled maintenance workflow without `NEXUS_DATABASE_URL` emits a warning and selects CI/local mode: `ci_selftest --only all` exercises local SQLite backup, restore, reconciliation, and housekeeping, and the restore-drill job builds/restores a local application-schema artifact. These local checks do not perform a production PostgreSQL backup or use the remote provider; the workflow behavior is unchanged. **Owner decision pending: should scheduled runs fail without the URL?**

Compose's dashboard service runs the full `nexus_ai_agent.api.app:app` in a separate container without the bot's `./data` mount. With a shared `NEXUS_DATABASE_URL`, dashboard application-record queries use the same PostgreSQL database; in SQLite mode its configured file is container-local and differs from the bot's bind-mounted database. In both modes, `api/app.py::get_creative_registry` creates a local SQLite queue sidecar and local artifact directory. The API lifespan acquires ownership and resumes jobs, while `create_video_edit_job` and `submit_studio_render` can enqueue work; this is a second independent executor and violates the one-queue rule (Law 19), not a harmless read-only dashboard. The default Compose bot uses the Dockerfile polling command and does not serve an HTTP API, so the repository does not currently provide the proposed dashboard-to-bot API routing topology. Do not share a SQLite file across containers or mount it read-only as a workaround: WAL readers may need the `-shm` file and cross-container SQLite sharing is fragile. A future/separately configured single-queue-owner design may route dashboard operations through an API once that API and ownership model exist; a shared PostgreSQL URL alone centralizes application records, not the queue.

**Evidence.** `koyeb.yaml:32`; `src/nexus_ai_agent/api/app.py:397-398, 521-522, 83-110, 116-160, 699`; `src/nexus_ai_agent/worker.py:17-23`; `src/nexus_ai_agent/api/studio.py:261-303`; `docker-compose.yml` (bot volume, no dashboard volume); `.github/workflows/maintenance.yml:57-59, 124-150, 194-249`; `docs/ops/DEPLOY_RUNBOOK.md`; `docs/ops/deployment-koyeb.md`. Compose config could not be validated because `docker` is not installed; no compose change is made.

## D-0045 — A guard is proved by removing it: the remediation mutation campaign

**Date:** 2026-12-04. **Status:** accepted evidence rule (CI job `remediation-guard-mutations`); no runtime behaviour changes.

**Decision.** The Wave 9 campaign proves the real-media *engine* is load-bearing; it says nothing about the guards this round added on the HTTP boundary, in the staging helper and in the error translator, each of which has its own focused suite. `scripts/run_remediation_guard_mutations.py` therefore re-uses that harness's AST machinery (one implementation of "parse the real module, change one node, unparse it") and adds four rules: **per-mutant suite** (a staging mutant is judged by the staging suite, so a kill cannot come from an unrelated test), **per-group baselines** (a pre-existing failure may not be read as a kill), **dirty-tree refusal** (bytes that differ from the commit make the verdict meaningless), and **SHA-256 restoration** (byte-identical tree afterwards, verified). A mutant that the harness cannot build is reported `INVALID`, never assumed dead; an `EQUIVALENT` mutant must carry its justification on the entry and is printed with it.

**Result.** 12 mutants, 11 `VALID_KILL`, 0 unexplained survivors, 1 `EQUIVALENT` (R07: removing the open-time size budget changes *when* an oversize source is refused, not *whether* — the in-copy budget raises the identical `SOURCE_TOO_LARGE` after `max_bytes + 1` bytes; the check stays because it refuses without copying the file).

**What the campaign found.** Three defects in this round's own tests, all fixed in the same change. (1) The G2 concurrent-writer test asserted a refusal code while a tight unbounded append loop could push the source past `max_bytes`, so the refusal arrived as `SOURCE_TOO_LARGE` from a different check — measured roughly one failure in ten under load, and it meant the identity comparison was never exercised whenever the budget got there first; the writer is now throttled and bounded. (2) Neither the before/after `fstat` comparison nor the in-copy budget had an assertion that only it could satisfy: a staged copy's digest always describes the bytes actually copied, so "digest matches" proves nothing about a torn snapshot, and an identical refusal code from a second check hides the first. Both are now pinned by deterministically interposing on the first `os.read` of the copy (`test_a_source_changing_mid_copy_is_refused_even_though_the_digest_would_verify`, `test_a_source_growing_past_the_budget_mid_copy_is_too_large`). (3) Two mutants were initially `INVALID` because the matcher compares against `ast.unparse` output, which renders string literals with single quotes; the harness reported that rather than silently accepting a zero-kill result.

**Evidence.** `scripts/run_remediation_guard_mutations.py` (73 s, 12 mutants, three baselines: 244 + 7 + 7 tests); `.github/workflows/ci.yml` job `remediation-guard-mutations` (isolated worktree, `git diff --exit-code` on both trees after the run); `tests/unit/creative/real_media_vertical_slice/test_media_source_staging.py` (19 tests).

## D-0046 — The remediation branch is the platform-bound session branch

**Date:** 2026-12-04. **Status:** accepted clarification (no code change).

**Decision.** The remediation work for v3.13.0 is carried on the branch the platform bound to the authoring
session (`arena/42cf7335-nexus-ai-agent`). That branch **is** the remediation branch. The branch name is not a
constitutional requirement: no invariant in `docs/CONSTITUTION.md`, no law and no gate in `nexus_ai_agent.nagar`
refers to a branch name, and none is added here. A work item is identified by its commit subject, its tests and
its evidence, not by the ref it happens to sit on. Renaming, re-cutting or rebasing onto a differently named ref
would invalidate every head-bound artifact in `docs/audits/benchmarks/` for a cosmetic reason, so it is not done.

**Evidence.** `docs/CONSTITUTION.md` (twenty invariants, none of which mentions a branch); `git rev-parse
--abbrev-ref HEAD` in the authoring session; `docs/audits/benchmarks/*` (each artifact names a 40-hex
`source_revision`, never a ref).

## D-0047 — LK-1: the claim is a lease, and the lease is fenced by an epoch

**Date:** 2026-12-04. **Status:** accepted; implemented in this round.

**Decision.** A reservation of `(project_id, idempotency_key)` is a **lease**, not a lock. The claims row carries
`claim_epoch` and `lease_expires_ns`; `NEXUS_MEDIA_SLICE_CLAIM_TTL_S` sets the length, is validated to
`[60, 86400]` and defaults to `900` (a typo is a configuration error, never a silent clamp). A **live** lease
refuses a second worker with `409` and says how long is left; an **expired** lease is reclaimed with
`claim_epoch + 1` and the render runs; every later write (the CAS record, the seal, the rollback) is conditioned
on the epoch, so the worker that lost its lease gets `ClaimEpochStaleError` (a `409`) instead of sealing a
passport over the new owner's work. A database written before this change gains both columns on open, and its
undated `IN_PROGRESS` rows are reclaimable, because nothing is known about whether that worker is alive.

This supersedes the earlier statement in `docs/KNOWN_LIMITATIONS.md` that `IN_PROGRESS` leases are advisory: the
lease now has a deadline and a fence. What remains true is the operational note — an operator can still see a
stuck claim, and the reclaim happens on the next attempt rather than on a timer.

**Evidence.** `tests/unit/creative/real_media_vertical_slice/test_claim_lease.py` (24 tests: TTL parsing and
bounds, live-lease refusal, reclaim with `epoch + 1`, stale-epoch seal refused with no passport written, stale
worker cannot delete the new owner's row, legacy table migration); mutation mutants `R13`-`R16` in
`scripts/run_remediation_guard_mutations.py` (all `VALID_KILL`); `src/nexus_ai_agent/creative/
real_media_vertical_slice/vertical_slice_orchestrator.py` (`_claim_phase_one`, `_record_claim_cas`,
`_seal_phase_three`, `_abandon_claim`).

## D-0048 — The guard-mutation campaign: 18 mutants, 17 kills, 1 documented equivalent

**Date:** 2026-12-04. **Status:** accepted evidence rule; CI job `remediation-guard-mutations`, `timeout-minutes: 20`.

**Decision.** `scripts/run_remediation_guard_mutations.py` grew from 12 to **18** mutants and now covers the
remaining load-bearing guards: the lease (`R13`-`R16`: live-lease refusal, the epoch fence at seal, the epoch
increment on reclaim, the TTL bounds), the request fingerprint's `rational_source_out` field (`R17`, via a new
`dict_drop` mutation kind -- `dict_set` cannot express "this field is no longer hashed") and the directory
`fsync` after the CAS rename (`R18`). Result: **17 `VALID_KILL`, 0 survivors, 1 `EQUIVALENT` (`R07`), 0
`INVALID`**, 142.6 s including three baselines (269 + 7 + 7 tests).

`R07` (the open-time size budget) stays `EQUIVALENT`, with the experiment rather than an assertion: for a source
larger than the budget, the unmutated module refuses with `SOURCE_TOO_LARGE` after reading **0** bytes and the
mutant refuses with the **same status and code** after reading **2 097 152** bytes. No caller-visible value
differs; the check is kept because refusing without copying an oversize file is the point, and a campaign that
reported `18/18` would be reporting a number it had engineered.

Two gaps were found by mutants that would have been survivors, and were closed before this decision was written:
nothing proved that `source_out` alone changes the request fingerprint (`R17`), and nothing proved
`fsync(file) -> os.replace -> fsync(parent)` for the CAS publish (`R18`).

The campaign's shared AST machinery also gained a correctness fix: `replace_stmt` matched the *unparse text* of a
statement, and a compound statement's text contains its children, so the first hit was the enclosing `try`/`with`
-- a different mutation from the one written down. It now only replaces leaf statements. Mutants `R11`/`R12` were
re-reported against the guard they actually target (the AST leak guard) after the fix.

**Evidence.** `scripts/run_remediation_guard_mutations.py`; `scripts/run_wave9_real_media_slice_mutations.py`
(`dict_drop`, `_is_compound`); `.github/workflows/ci.yml` (`remediation-guard-mutations`, 20 minutes).


- **r18 (2026-12-04, v3.13.0 remediation round — ADDENDUM-5B S1, owner-directed):** the invariant
  numbering in the round's own prose was reconciled against the authoritative owner list of 20
  (`docs/CONSTITUTION.md`, sections 1–20, which match the owner list verbatim). The old report had
  cited "Invariant 6 (proof by removal)", "Invariant 7 (durability of the ledger)", "Invariants 3 & 4"
  for identity, and "Invariant 17 (no metric without its method)"; none match the owner list. Those
  strings appear nowhere in the repository — they existed only in the old report text, which is
  replaced by this round's report. Every in-repo citation was re-checked: `Invariant 17`
  (fail-closed: `src/nexus_ai_agent/api/studio_role_gateway.py:40/855/991`,
  `src/nexus_ai_agent/api/auth_first_route.py:6`, `docs/architecture/CREATIVE_STUDIO.md:223`,
  `docs/architecture/SECURITY.md:193`) and `Invariant 19` (single authority:
  `src/nexus_ai_agent/api/studio_l4_certification_api.py:12`,
  `src/nexus_ai_agent/api/studio_real_media_slice_api.py:253`,
  `docs/KNOWN_LIMITATIONS.md:13`, `docs/audits/REMEDIATION_ROUND_2026-12-04.md:182`,
  `docs/DECISION_LOG.md` r17) are both correct under the owner numbering. `docs/CONSTITUTION.md`'s
  numbering warning (lines 8–15) already disclosed that the *pre-existing* inline comments use an
  older offset-by-~four numbering and were deliberately left unrewritten.

- **r19 (2026-12-04, v3.13.0 remediation round — ADDENDUM-5B B1, owner-directed):** the R07
  equivalence claim is **retracted**. R07 ("skip the size budget on the opened descriptor") was
  previously classified an equivalent mutant because the in-copy budget check raises the same
  caller-visible refusal. The re-run campaign with the new observable proves it is a real guard:
  a 3 MiB source against a 64 KiB budget reads **0 bytes** with the open-time check and
  **1 048 576 bytes** (one `_COPY_CHUNK`) without it (`os.read` interposition, real kernel path).
  The mutation campaign was re-run at HEAD `4049eeab0`: **18 mutants · 18 VALID_KILL (100.0%) ·
  survived=[] · equivalent=[] · invalid=[] · 143.3 s** — the previous 17/18 with `equivalent=['R07']`
  is superseded. Tests: `test_an_oversize_source_is_refused_without_reading_a_byte` and
  `test_a_source_within_the_budget_is_read_exactly_once_and_completely` in
  `tests/unit/creative/real_media_vertical_slice/test_media_source_staging.py` (commit `4049eeab0`).

- **r20 (2026-12-04, v3.13.0 remediation round — ADDENDUM-5B S7, owner-directed):** the
  `F-16` head-bound artifact family rule deleted two stale benchmark artifacts from the worktree:
  `docs/audits/benchmarks/wave9_real_media_slice_4f9fc719a28b.json` and
  `docs/audits/benchmarks/wave9_real_media_slice_4f9fc719a28b.md`. They are superseded by the
  head-bound artifacts `wave9_real_media_slice_956007f1377c.{json,md}` and
  `w0_w3_l4_closure_benchmark_23680a135670.{json,md}`, which carry the digests bound to the current
  HEAD; an artifact whose name does not encode the HEAD it was produced at cannot be cited as
  evidence. The git blobs are unchanged on `origin/main`
  (`cd400feb0e2039cb9a1483f5d0a5bc7420490f19`, `7f6e016bc9ff649cb13ed8781173ced8672f7d07`) and remain
  retrievable from history, so the deletion is a worktree purge, not a loss of auditable evidence.

- **r21 (2026-12-04, v3.13.0 remediation round — ADDENDUM-6 Part C, owner-directed):** the **D8
  determinism test** is committed under `tests/verification/l4_canary_and_replay/test_d8_bridge_determinism.py`.
  It runs **K=5** trials of the same canonical input through `StudioUnifiedAuthorityBridge` with an
  **ACTIVE** channel binding (one tenant, one project, one OWNER), each trial resolving
  `verify_worker_execution_authority` and reducing the proof's canonical tuple to a JCS (RFC 8785)
  SHA-256 digest. All five 64-hex digests are printed and asserted **identical** (deterministic).
  Two negative controls prove the gate is not vacuously satisfied: a **synthetic probe** with a
  foreign `binding_ref` makes the bridge fail closed (`StudioAuthorityBridgeError`) and never mints a
  proof, and a hand-built canonical tuple with a tampered `binding_ref`/`principal_id`/`project_id`/
  `role` hashes to a **different** digest. A fixed injected clock makes `verified_at_utc` deterministic
  across trials, so the digest equality is a property of the bridge, not of the clock.

- **r22 (2026-12-04, v3.13.0 remediation round — ADDENDUM-6 Part B/A5, owner-directed):** the
  remediation mutation harness `scripts/run_remediation_guard_mutations.py` was **reworked to mutate a
  full-tree copy** rather than the live working tree. It now copies the repository into a
  `mktemp -d` sandbox, mutates and tests **only the copy**, purges bytecode after each mutant and in a
  `finally` block, and `shutil.rmtree`s the sandbox. Re-run **ALONE**: **18 mutants · 18 VALID_KILL ·
  114.8 s**, with the live tree left clean (no commit created while mutated). This satisfies the
  ADDENDUM-6 prohibition on running the mutation harness against the live working tree; the restore
  command for the single previously-mutated file is
  `git checkout -- src/nexus_ai_agent/creative/real_media_vertical_slice/vertical_slice_orchestrator.py`.

- **r23 (2026-12-04, v3.13.0 remediation round — ADDENDUM-6 Part D1, owner-directed):** the two
  known-limitations registers were **merged into ONE**. `docs/engineering/KNOWN_LIMITATIONS.md` was
  folded into `docs/KNOWN_LIMITATIONS.md` (the engineering & operation-reality facts — the
  `OPERATION_MATRIX.json` header discrepancy and the dated S1–S6 engine-census entries — now sit under
  a single "Engineering & operation-reality facts" section), and the engineering file was deleted.
  Relative links were re-rooted (`../../` → `../`). `docs/README.md` was updated: the
  `KNOWN_LIMITATIONS.md` row now describes the merged single register, and the now-dangling
  `engineering/KNOWN_LIMITATIONS.md` row was removed. No `src/` file and no `OPERATION_MATRIX.json`
  was edited; no nagar-generated file was hand-edited.

- **r24 (2026-12-04, v3.13.0 remediation round — ADDENDUM-6 Part D, owner-directed):** **D9 is
  PARTIAL.** `WindowPolicy` **never existed in any reference**: `git log --all -S "WindowPolicy"`
  returns **0** commits, and `grep -rn WindowPolicy src/` returns nothing. The repository instead
  defines **`SLOWindow`** in `src/nexus_ai_agent/observability/slo_burn_calculus.py` (line 34, an
  exported dataclass used by the SLO burn calculus). The **meaning of the value `900`** referenced
  under D9 is **unknown** — no `WindowPolicy` symbol or `900` window constant exists to anchor it, so
  the D9 item cannot be resolved to a concrete code object and is recorded as PARTIAL rather than
  claimed resolved.

- **r26 (2026-12-05, v3.13.0 remediation round — ADDENDUM-7 STEP 7 correction, owner-directed):**
  **CORRECTION of the prior "all gates green, PR mergeable" report.** The earlier ADDENDUM-7 report
  (head `74c0833c`) declared every gate green and PR #386 mergeable. That claim was written from
  **local chunked pytest runs under a hand-pinned venv (`opentelemetry<1.46`), not from a real CI
  check**, and is recorded here as **incorrect**. The actual GitHub state, read from the GitHub API
  for head `74c0833c790eda263616524a97e4e46094ed4b58`, is `mergeable_state = "blocked"`: the required
  `test (pytest -m "not slow")` job and all three `python-parity` legs (3.10/3.11/3.12) fail with the
  **same 9 test ids**. Those 9 were previously mis-classified as "ORDER-class, green in isolation" and
  dismissed; in real CI (full `pytest`, no chunking) they fail, so the ORDER reason differs from the
  local hand-pinned environment and the failures are **real for the merge gate**. Root cause (r27):
  `tests/unit/test_app_coverage_branches.py::test_telegram_webhook_returns_400_for_an_unparsable_update`
  set `app.state.webhook_application` with no cleanup; `/readyz` reads `webhook_application` before
  `runtime_application`, so the leaked app (no `bot_data`) forced `startup_ok=False` in every later
  readyz/backend-policy/security-hardening test. Fixed by cleaning up the leaked state keys. This entry
  records the correction before the fix is pushed and CI-verified.

- **r27 (2026-12-05, v3.13.0 remediation round — ADDENDUM-7 STEP 7 fix, owner-directed):** root cause
  of the 9 failing tests is a **test-isolation state leak**, NOT a readyz code defect and NOT a
  python-version environment difference. `test_telegram_webhook_returns_400_for_an_unparsable_update`
  set `app.state.webhook_application` (an `_App` with `bot=None`, `update_queue=None`, no `bot_data`)
  and `app.state.webhook_secret` with no cleanup. `/readyz` (`src/nexus_ai_agent/api/app.py`) reads
  `application = getattr(app.state, "webhook_application", None) or getattr(app.state,
  "runtime_application", None)` — `webhook_application` is read FIRST — so the leaked app yields
  `startup_state=None` → `startup_ok=False`, producing `NOT_READY` (instead of `DATABASE_UNAVAILABLE`)
  and 503 (instead of 200) in the 7 readyz/backend-policy tests, and corrupts the webhook auth path
  in `test_webhook_rejects_wrong_or_missing_secret` (403 instead of 503). **Fix:** wrap the test body in
  `try/finally` and pop `webhook_application`/`webhook_secret` from `app.state._state` afterwards, so
  the test cannot leak into later tests. **Reproduced** with the exact CI command plus the leaking file
  first: 9 failed/50 passed before the fix, 59 passed after. **The readyz production code is correct**
  and was not changed; **no assertion was weakened.** This mirrors the autouse cleanup fixture already
  present in `tests/unit/test_webhook_mode.py`.

- **r25 (2026-12-04, v3.13.0 remediation round — ADDENDUM-7 STEP 1, owner-directed):** PR #385
  (`arena/master-v3-13-l4-remediation-closure`, head `cd4e8eb10b7efc017a2cd3705cc7316132792656`,
  5 commits, 6 files) was **merged into `origin/main`** by `bot523h` at
  **2026-12-04T16:13:56Z**, merge commit `3c7c85474a76cd31adf1dd371da4ca05feb7465f`. This moves
  `origin/main` from `f463a9f66c3af53ec4063ef81a3145838c97b6b0` to `3c7c85474a76cd31adf1dd371da4ca05feb7465f`.
  The branch merged `origin/main` with a plain `git merge --no-ff` (no rebase). The only conflict was
  `docs/README.md` (a head-bound benchmark index table); resolved by taking main's version per the
  merge rules for generated/head-bound files. Main's only changes vs the old base were docs and
  benchmark artifacts (no `src/` changes); `.github/workflows/ci.yml` is a strict superset (main did
  not touch it), so no CI step is lost.
