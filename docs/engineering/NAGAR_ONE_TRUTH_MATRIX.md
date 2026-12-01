# NAGAR One — Technical Truth Matrix

Status: **living view**. Every `VERIFIED` row is connected to code **and** a
test or an observable run. Vocabulary: `VERIFIED` · `PARTIAL` · `MISSING` ·
`BLOCKED` · `DEFERRED`. Numbers are reproducible with the commands named in
`docs/architecture/TESTING.md` §6.

**Audit base:** `main` @ `b20d3972789ea1996c7b373ececc027ba0c6e27d`
(2026-11-28), the merge of PR #370 (`Studio Waves 4-6`: unified IBPC runtime,
durable revision pinning, preview readback, transactional execution outbox and
disaster recovery) atop #350–#354, #356 (`Wave 5`), #357–#360, #363 (`W11X`
phase 2: GUM uncertainty engine + perception gate), #368 (`W11X` phase 3b) and
the maintenance-containment work of #371.

The previous base `3ee52c4f` (2026-11-25) survives only as lineage. Its Stage 3
rows were true of *that* tree — session, approval and privacy were in-process
then — and they are **superseded**, not merely aged: this base ships durable
stores for all three. Every row below was re-derived from code and a named test
on `b20d3972`, never copied forward from the older text.

| Capability | Status | Implementation site | Test / evidence | Remaining gap |
|---|---|---|---|---|
| Project identity | VERIFIED | `storage/models.py::AppProject`; `creative/studio/models.py::Project` | `tests/unit/test_durable_project_state.py` | — |
| ProjectRevision (durable) | VERIFIED | `creative/project_state/store.py::SqlProjectRevisionStore`; `storage/models.py::ProjectRevision` | `tests/integration/test_durable_project_restart.py` (new process rebuilds identical id/hash) | — |
| WorkingRevision / AcceptedRevision | VERIFIED | `ProjectRevisionHead` (single CAS head) | `tests/integration/test_durable_project_concurrency.py` (one winner) | — |
| Revision CAS + durable persistence | VERIFIED | `store.py::commit` (conditional UPDATE) | same + `durable_project_state_mutations.py` (29/29) | — |
| Asset Library (ingest/blob/identity) | VERIFIED | `creative/assets/*` | `tests/…/test_asset_library_*`; `scripts/asset_library_mutations.py` | — |
| AssetVersion (immutable, measured) | VERIFIED | `assets/models.py::AssetVersion`; `storage/models.py::AssetVersion` | asset-library suite | — |
| Revision ↔ AssetVersion binding (published artifact) | VERIFIED (this mission) | `project_state/store.py::SqlArtifactBindingStore`; `storage/models.py::ProjectArtifactBinding` | `tests/integration/test_durable_project_revision_pinning.py` (bind/re-verify/repoint/cross-project/fail-closed + the F1 inside-window takeover retraction + token-scoped/monotonic/concurrent fencing + the adversarial cross-job non-seizure) and `tests/integration/test_artifact_binding_postgres_concurrency.py` (real OS processes, PostgreSQL: cross-job non-seizure, owner-only retract, racing advances); harness 29/29 (14 Slice-2 mutants) | AssetVersion *row* binding is by measured `sha256`; a later slice may pin the `version_id` explicitly |
| Creative Intent (typed) | VERIFIED (narrow) | `application/creative_intent.py::CanonicalCreativeIntent` | `tests/…/test_canonical_creative_execution.py` | Trim-only; broader op coverage is later |
| Typed Creative IR / AST | VERIFIED (studio-local) | `creative/spine/models.py`; `creative/rendering/ir.py` | spine + render-lane tests | — |
| Compiler / Command DAG | VERIFIED | `creative/spine/compiler.py`; `creative/rendering/compiler.py` | compiler tests | — |
| Policy / Authority boundary | VERIFIED | `creative/studio/bus.py::CommandBus.dispatch` (9-stage fail-closed) | `tests/…/test_command_bus_*` | — |
| CommandBus (single write path) | VERIFIED | `creative/studio/bus.py` | bus suite | — |
| Job queue + attempt fencing | VERIFIED | `adapters/in_process_job_queue.py` | queue suite; `scripts/queue_ownership_mutations.py` | — |
| Worker revision pinning (admission → execution) | VERIFIED | `creative/render_jobs.py::_resolve_pinned_project` | `test_durable_project_revision_pinning.py` (moved head, vanished/tampered pin) | — |
| Render + Attempt staging | VERIFIED | `creative/render_jobs.py`; `rendering/executor.py` (`.part` → atomic rename) | render-lane tests; `scripts/task255_mutation_probes.py` | — |
| Independent verification (artifact-level) | VERIFIED | `jobs/verification.py`; `jobs/creative_verification.py` | verifier suite | Footprint-level verifier lives in `nagar/ibpc/footprint.py` (video scope) |
| Artifact Passport | VERIFIED (durable) | `provenance/passport.py`; `jobs/creative_passport.py` | `tests/integration/test_provenance_passport_e2e.py` | Passport→pinned-revision/AssetVersion link is **Stage 2** (slice-3, gated on PR #294) |
| Provenance journal (hash-chained) | VERIFIED | `provenance/journal.py`, `models.py` | provenance suite | — |
| Creative Graph / lineage | VERIFIED (Stage 2-A projection; spine DTO unification pending Wave 2) | `provenance/graph.py::CreativeGraph` (durable, RFC 8785 JCS, causal invalidation + Wave 0 P3 hardening); `creative/spine/models.py::CreativeGraph` (in-memory) | `tests/unit/test_creative_graph.py`; `tests/unit/test_creative_graph_mutations.py` (17/17 killed); spine tests | Unify spine `CreativeGraph` as planning DTO over durable `provenance/graph.py::CreativeGraph` + transactional `provenance_outbox` reconciler (Wave 2) |
| Session / Turn persistence | VERIFIED (durable, single-host SQLite) | `nagar/ibpc/session.py::DurableLiveSessionStore` — SQLite WAL; every mutation runs `BEGIN IMMEDIATE` under `busy_timeout=5000`, `foreign_keys=ON`, `synchronous=FULL`; `UNIQUE(session_id, turn_index)` keeps turn order monotonic, and a per-session `idempotency_key` dedupes a retried turn (a different payload under the same key is a conflict, not a retry) | `tests/unit/test_wave3_ibpc_durability.py`: WAL-pragma + monotonic ordering (invariant A), idempotency dedupe (B), stale-revision refusal + advance (C), concurrent turn serialization (F), and **full restart recovery with replay refusal (E)**; `tests/integration/test_nagar_studio_e2e_vertical_slice.py` | Path is `queue/ibpc_sessions.sqlite3` (`durable_session_store_path`). One writer per file: sharing the store across hosts would need a real database, not SQLite |
| Approval persistence + replay prevention | VERIFIED (durable, single-use CAS) | `nagar/ibpc/approval.py::DurableApprovalLedger` — WAL, `synchronous=FULL`, and every outermost operation holds `BEGIN IMMEDIATE`, so the single-use check and the consume happen under one write lock; the job id a grant reserves is derived deterministically (`nagar/ibpc/execution_outbox.py::derive_reserved_job_id`) and stored on the outbox row, so a replay resolves to the same reservation | `tests/unit/test_wave3_ibpc_durability.py` (safe close/pause/abort revokes approvals, invariant D; restart then replay refused, invariant E); `tests/integration/test_studio_multiprocess_crash_recovery.py`; `scripts/ibpc_security_mutations.py` (13/13) | Path is `queue/approvals.sqlite3` (`durable_approval_ledger_path`). Durability is per database file: two independent SQLite files are two independent truths, never one shared ledger |
| Privacy consent + cloud egress | VERIFIED (durable, append-only audit) | `nagar/ibpc/privacy.py::DurablePrivacyConsentStore` — WAL, `foreign_keys=ON`, `synchronous=FULL`, LOCAL_VAULT default with a typed refusal for any non-local provider; `nexus_privacy_consent_audit` is append-only **by trigger** (`trg_privacy_audit_no_update` and `trg_privacy_audit_no_delete` both `RAISE(ABORT)`), and no audit row carries raw media | `tests/unit/test_wave3_ibpc_durability.py` (Durable grant → immediate revoke → expiry → append-only audit; cross-project revoke refused; an external provider needs the exact provider id) | Path is `queue/privacy_consents.sqlite3` (`durable_privacy_consent_path`) |
| Studio API / Telegram adapter | VERIFIED (HTTP surface on both lanes; Telegram is one adapter) | `api/studio.py` (state, render admission, authorized artifact download), `api/studio_ibpc.py` (the **single** runtime root: `durable=True`, one `IBPCService` for the conversational and the readback routes), `api/studio_surface.py` (`/studio/app`), `api/studio_web.py` (capability matrix), `bot/creative_surface.py` (channel adapter) | `tests/unit/creative/studio/test_wave4_studio_http_wiring.py`, `tests/integration/test_studio_unified_runtime_http_e2e.py`, `tests/unit/test_studio_surface*.py` | A capability still has no Telegram-free *client* in every lane (the `/studio/app` surface covers the conversational lane; the artifact download is a backend route with no download UI in the legacy PWA shell) |
| Revision pinning (durable) | VERIFIED | `creative/studio/revision_pinning.py::DurableRevisionPinningStore` (file `studio_revision_pins.sqlite3`) | `tests/unit/creative/studio/test_revision_pinning.py`, `tests/integration/test_studio_revision_authority.py`, `tests/unit/creative/studio/test_wave4_revision_pin_route.py` | — |
| Execution outbox (transactional) | VERIFIED | `nagar/ibpc/execution_outbox.py::DurableExecutionOutboxStore` (file `studio_execution_outbox.sqlite3`; deterministic `derive_reserved_job_id`) | `tests/unit/creative/ibpc/test_execution_outbox.py`, `tests/integration/test_studio_outbox_service_seam.py`, `tests/integration/test_studio_multiprocess_crash_recovery.py` (real OS processes) | — |
| Preview readback | VERIFIED | `creative/studio/preview_readback.py::PreviewReadback` | `tests/unit/creative/studio/test_preview_readback.py` | — |
| Disaster recovery (hot backup + restore) | VERIFIED for SQLite; **BLOCKED** for PostgreSQL | `creative/studio/production_dr.py::StudioDisasterRecoveryManager` (the *Manager*, not a "Service"; hot backup, manifest, restore, `DisasterRecoveryError`, governor saturation) | `tests/unit/creative/studio/test_production_dr.py`; `maintenance/ci_selftest.py` reports the flag | `production_postgres_dr_verified: false` — the PostgreSQL + B2/R2 restore drill has not run, so the bundle only claims what a local restore proved |
| `/studio/app` product surface | VERIFIED (single-process, in-memory session registry) | `api/studio_surface.py` — one literal route per allow-listed asset (no directory serving, no request-derived path), CSRF marker enforced **before** the session is resolved, principal token exchanged for an opaque server-side handle in the `nexus_studio_principal` cookie (1 h TTL), failed-login limiter 5 per 60 s per client, and `PrincipalSessionRegistry` bounded at **512 sessions total / 8 per principal** with per-principal oldest-first eviction | `tests/unit/test_studio_surface.py`, `tests/unit/test_studio_surface_security.py` (the authenticated-route table and the installed router must agree) | Sessions do not survive a process restart and are not shared between workers; nothing here binds `AppPrincipal` membership, it binds a principal **token** |
| Authorized artifact download (streaming) | VERIFIED (backend route) | `api/studio.py::download_studio_artifact` → `creative/artifact_download.py::authorize_artifact_download` (completed job, independent verifier `PASS`, valid passport + cryptographic seal, on-disk `SHA-256`, one `open` per stream); matrix row `artifact_download` in `api/studio_web.py` is `VERIFIED` | `tests/integration/test_studio_artifact_download.py` (17 cases: streaming, cross-project 404, traversal 403, malformed 422, passport/byte mismatch 409, unconfigured 503), `tests/unit/test_artifact_download_gates.py` | No download affordance in the legacy PWA shell (`web/static`); the route is the contract, a button is UI work |
| Recovery / restart behavior | VERIFIED (queue + revision + IBPC) | queue recovery; `durable_project_restart.py`; `DurableLiveSessionStore`/`DurableApprovalLedger` restart recovery | `tests/integration/test_durable_project_restart.py`; `tests/unit/test_wave3_ibpc_durability.py` (invariant E); `tests/integration/test_studio_multiprocess_crash_recovery.py` | Recovery is single-host: a multi-worker deployment needs a shared store first |
| Personal cloud vault (BYOS drivers) | VERIFIED | `storage/personal_cloud_vault/byos_drivers.py` (Local / S3 SigV4 / portable bundle), `crypto_chunk_envelope.py`, `sync_journal_manager.py` | `tests/storage/personal_cloud_vault/` (3 files, 93 cases) + `tests/unit/test_personal_cloud_vault_lease_fence.py` (final lease fence under a landed lease) | GC/streaming residency ceiling is measured by `tracemalloc` and is environment-sensitive outside the CI image; see `docs/architecture/TESTING.md` §7 |
| Storyboard compiler (typed manifest) | VERIFIED (library **and** one production consumer) | `creative/storyboard_compiler/{bilingual_script_parser,cinematography_solver,editorial_cut_solver}.py` | `tests/creative/storyboard_compiler/` (199 cases at this base) incl. HMAC seal, whole-script substitution, and the strict-anchor gate; `tests/e2e/test_nagar_one_vertical_slice.py` and `tests/integration/test_storyboard_render_{queue,refusals}.py` exercise the consumer | **Corrected:** `src/` *does* call `compile_storyboard` — `creative/storyboard_render.py::render_storyboard` (step 2, "compile and seal") and `creative/studio_cas_vault_bridge.py` both do. What remains true is narrower: the *legacy* delivery path (`delivery.*`) does not consult the manifest; the `storyboard.render` vertical slice is the consumer |
| Resource packs + hyper compiler | VERIFIED (library) | `storage/resource_packs/`; `creative/hyper_compiler/` | `tests/storage/resource_packs/`, `tests/creative/hyper_compiler/` | Pack activation in the live lanes is later work; the trust plane itself is gated by `scripts/pack_trust_mutations.py` |
| Migration schema (single head) | VERIFIED | `migrations/versions/*` (head `20261112connect`) | `tests/unit/test_migrations.py` (upgrade=exact schema, no drift, downgrade empties) | — |

## Stage gates (as of 2026-11-28, `main` @ `b20d3972`)

- Stage 0 (contract + matrix + freeze) — **CLOSED**: this matrix, the product
  contract and the architecture pages are the frozen frame.
- Stage 1 (durable Project ↔ Revision ↔ AssetVersion) — **IMPLEMENTED**;
  `task-282-slice-2` merged as PR #319 (`6838c543` lineage) and verified at the
  current base.
- Stage 2-A (durable CreativeGraph DAG + RFC 8785 JCS + causal invalidation) —
  **LANDED** in PR #359 (`provenance/graph.py::CreativeGraph`) with Wave 0 P3
  hardening (read-only URI `restore()`, terminal-node/edge epistemic promotion
  refusal, `GRAPH032` `revision_count` parity check). Stage 2-B (Queue-to-
  Provenance transactional outbox, spine DTO unification, and Passport
  Revision/AssetVersion cryptographic binding) is **Wave 2** target work.
- Stage 3 (production-grade Live Editing: durable session/approval/privacy) —
  **PARTIAL / IMPLEMENTED + INTEGRATED**. The backend runtime is wired
  (`api/studio_ibpc.py` builds one `durable=True` runtime for every Studio
  route), revision pinning is enforced on the execution path
  (`DurableRevisionPinningStore`), execution produces artifacts through the
  transactional outbox (`DurableExecutionOutboxStore`), preview readback exists
  (`PreviewReadback`), the disaster-recovery manager exists
  (`StudioDisasterRecoveryManager`), and the authenticated `/studio/app` surface
  is wired end to end. **What remains:** the full rich media editor, a
  multi-principal session store (today's `/studio/app` registry is
  single-process in memory, 512 sessions total / 8 per principal), and the
  PostgreSQL restore drill that would flip `production_postgres_dr_verified` to
  true. Those three are named gaps, not hidden ones.

The board (`.agents/board.json` → `next_work`) is the only source for the live
queue; this document deliberately does not mirror it, because a copy of a moving
list is stale by construction. A row in this matrix is promoted only when its
code *and* its test are in the same commit — planning language is never
evidence.
