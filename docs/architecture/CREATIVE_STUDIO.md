# Nagar Creative Studio

> SNAPSHOT as of 2026-12-04; authoritative counts: OPERATION_TRUTH.json (live: 9 builtin packs, 83 pack ops, 94 runtime ops).

**Status:** Living document (wave state + coverage matrix regenerated each release)
**Scope:** the capability model, the pack substrate, the command bus, the render lane, and the honest coverage ledger
**Verified against:** `main` @ `9ec312c` (re-measured 2026-09-24 during task-166) — numbers below were produced by executing the builders and the CLI, not by reading names

Nagar is the studio inside NEXUS: a typed, permissioned, *pure-by-default* media pipeline whose only impure step is a single FFmpeg process at the very end.

---

## 1. The shape in one picture

```mermaid
flowchart TB
    subgraph pure["Pure (stdlib + pydantic + studio) — deterministic, fast tests"]
        cmd["TypedCommand envelope<br/>protocol v1 + idempotency_key + preconditions"]
        bus["CommandBus<br/>validate → authorize → apply atomically"]
        reg["CapabilityRegistry<br/>Domain > Capability > OperationSpec"]
        packs["9 builtin packs (83 pack ops; 94 runtime ops): edit · motion · audio · caption · color/delivery · slideshow · perception · scene · portrait"]
        proj["Project state<br/>Timeline/Track/Clip/AssetRecord/EffectLayerRef<br/>derived state_hash"]
    end
    subgraph impure["Impure — one process, one file, one measurement"]
        lane["Render lane<br/>LaneIR → filtergraph → argv → FFmpeg"]
        probe["probe_video + sha256 evidence"]
    end
    cmd --> bus --> reg --> packs --> proj
    proj -->|lane_ir_from_project| lane --> probe
```

The split is the load-bearing decision: **evidence is gathered above the bus** (probing, analysis, image generation), **handlers inside the bus stay pure**, and **execution happens exactly once, in the lane**. See [`../DECISION_LOG.md`](../DECISION_LOG.md) Wave 2/2c entries.

## 2. Capability model

| Concept | Type | Meaning |
|---|---|---|
| Domain | `Domain` | first id segment: `media`, `timeline`, `motion`, `audio`, `caption`, `color`, `delivery`, `slideshow`, `system` |
| Capability | `Capability` | a named grouping inside a domain (for example `timeline.edit`) |
| Operation | `OperationSpec` | `operation_id`, typed `input_model` (pydantic, `extra="forbid"`), handler, `permission_level`, `undoable` |
| Envelope | `TypedCommand` | Protocol `nagar.command.v1`, envelope schema 1 (legacy) or 2 (explicit `actor`, `target.project_id`, `provenance`); typed `input_refs`, execution policy, request context, optional capability snapshot, idempotency key, preconditions. See [Gate 2](COMMAND_CAPABILITY_CONTRACT.md). |

**Permission ladder** (`PermissionLevel`):

| Level | Name | Behaviour | Example |
|---|---|---|---|
| A | Immediate | non-destructive, always allowed | `media.play`, `timeline.mark` |
| B | Reversible | applied as an atomic `EditTransaction`, undoable | `timeline.trim`, `motion.add_transition` |
| C | Confirmation | requires `confirmed: true` in the envelope | heavyweight/identity-changing ops (none registered yet) |
| D | Denied | refused by policy: shell, raw upload, code execution, anything unregistered | — |

**Dispatch pipeline** (`creative/studio/bus.py::_dispatch_locked`) — strict order, each step failing closed:
1. parse → 2. envelope + operation schema → 3. actor/project grant → 4. capability + version + permissions → **4b. capability lifecycle / pack gate** (`creative/studio/lifecycle.py`: `required_packs` must be `AVAILABLE`, or `EXPERIMENTAL` with the bus-level `allow_experimental=True`; unknown / `STUB` / `RETIRED` refuse) → 5. execution policy + A/B/C/D → 6. input refs + pinned time refs → 7. idempotency reserve/replay → 8. revision preconditions → 9. atomic apply + `EditTransaction` push (deep-copied `project` snapshots for safe reads).

The lifecycle gate is the single seam between the canonical Gate-2 contract and the pack runtime (board task-183): it runs after the actor grant (so an unauthorized actor can never be granted anything by pack metadata) and before the idempotency reservation and the handler (so a refused pack performs zero work). `allow_experimental` is composition-root state, never a command-envelope field and never a queue-row field: the render worker derives it from the canonical operation via the server-controlled `render_jobs.EXPERIMENTAL_OPT_IN_OPERATIONS` (exactly the surface operations on an `EXPERIMENTAL` pack, pinned by test), and `CreativeRenderPayload` (`extra="forbid"`) rejects a row that tries to carry an opt-in. Lifecycle = pack *maturity*; `packs/availability.py` = pack *runnability* at render/preflight time. See [`COMMAND_CAPABILITY_CONTRACT.md`](COMMAND_CAPABILITY_CONTRACT.md) §2.

`Project.state_hash` is **derived** from a canonical JSON serialization on every construction (revision excluded, so revision+hash preconditions survive undo cycles). A stored hash therefore cannot drift from the state it describes.

Undo is **transaction-scoped**: `system.undo` accepts an optional `transaction_id`, and the stage-9 handler refuses with `UndoConflictError` unless that id is still the newest editable transaction. The gate runs inside the handler, under the bus lock, so a rollback can never rewind a concurrent foreign edit (task-223; [`COMMAND_CAPABILITY_CONTRACT.md`](COMMAND_CAPABILITY_CONTRACT.md) §7.1).

## 3. The pack substrate (data, never code-on-arrival)

A pack is a directory with a `pack.manifest.json` validated against `nexus.capability-pack.v1` plus pure handler modules:

| Field group | Examples |
|---|---|
| identity | `manifest_schema`, `package_id`, `version`, `display_name` |
| capability surface | `capabilities: ["slideshow.compose", …]` |
| execution | `runtime.native` (`adapter_id`, `sandbox: in_process`, `network_required`), `runtime.browser` (`none`) |
| power | `permissions` (allow-list strings only), `network_policy`, `hardware_requirements`, `resource_budget` |
| supply chain | `artifacts` (with hashes), `security` (signature state), `external_binaries` |

**Rules that are enforced, not requested**
- No executable key at any depth of any manifest (`test_pack_manifest_is_data_only.py`).
- A pack's declared capabilities must equal the operations its registration function adds, and it must activate against its own manifest (`test_slideshow_adapter_boundary.py`).
- An **external** pack that declares an operation the runtime does not know is rejected at registration; a **builtin** pack may register with *pending* capabilities but cannot be activated until they resolve (`creative/packs/registry.py`).
- Verification reports every finding; the signature state is one of the nine `TrustState` values decided against the **trust root** (`creative/packs/trust.py`), never against the manifest's own claim. No shipped pack is `verified` today — all six carry a documented placeholder.
- `registered` ≠ `verified` ≠ `trusted` ≠ `active`: registration checks structure and policy, the trust root decides trust, and `PackRegistry.activate()` refuses any **external** pack whose state is not `verified` ([ADR 0006](adr/0006-capability-pack-trust-root.md)).

## 4. Pack inventory and the activation gap (re-measured 2026-09-24)

`nexus packs list` output on this branch (executed, not paraphrased — `signature state` is now the trust-root verdict):

| Pack | Version | Capabilities | Pending | Signature state | Trusted | Binaries |
|---|---|---:|---:|---|---|---|
| `nexus.audio.studio` | 1.0.0 | 10 | 0 | placeholder | False | — |
| `nexus.language.caption` | 1.0.0 | 10 | 0 | placeholder | False | — |
| `nexus.color.delivery` | 1.0.0 | 7 | 0 | placeholder | False | — |
| `nexus.edit.timeline` | 1.0.0 | 9 | 0 | placeholder | False | — |
| `nexus.motion.graphics` | 1.0.0 | 10 | 0 | placeholder | False | — |
| `nexus.slideshow.compose` | 0.2.0 | 6 | 0 | placeholder | False | ffmpeg |

The activation gap is **closed** (board task-126, landed): `cli.py::_packs_registry`
now composes `creative.packs.runtime.build_pack_registry()` — the runtime and the
CLI see the same **57** registered operation ids, and every builtin manifest
verifies clean. Activation remains an explicit, auditable step (`nexus packs
activate`), which is why `packs list` still reports each pack's `active` flag
as false until an operator activates it.

## 5. Coverage ledger vs. the TDD catalogue

Measured 2026-09-24 by diffing the operation ids in
[`../NAGAR_70_OPERATIONS_TDD.md`](../NAGAR_70_OPERATIONS_TDD.md) against
`build_runtime_registry().list_operations()`:

| Metric | Value |
|---|---:|
| Operation ids catalogued by the TDD (parsed, family-filtered) | 69 |
| Registered at runtime (CLI == builders) | **57 unique** |
| TDD ids implemented | 46 |
| TDD ids remaining | **23** |
| Registered beyond the TDD catalogue (post-TDD additions: slideshow 6, `media.pause`, `timeline.mark`, `system.undo`, `delivery.make_proxy_480p`, `delivery.render_master_4k`) | 11 |

Remaining, by family (all in the `portrait.*` / `scene.*` / `color.*` AI lanes):

| Family | Remaining ids |
|---|---|
| `portrait.*` (10) | `detect_landmarks`, `smooth_skin`, `whiten_teeth`, `retouch_blemish`, `enhance_eyes`, `relight_face`, `background_blur`, `mask_hair`, `correct_gaze`, `stabilize_face` |
| `scene.*` (10) | `detect_shot_boundaries`, `auto_reframe_subject`, `remove_object`, `remove_background`, `replace_sky`, `segment_subject`, `track_object`, `track_face`, `find_subject_moment`, `remove_logo` |
| `color.*` (3) | `white_balance`, `deband_denoise`, `hdr_tonemap` |

All `motion.*`, `audio.*`, and `timeline.*` TDD ids are now registered.

## 6. The render lane

| Property | Implementation |
|---|---|
| Typed ops | 9 (`TrimOp`, `SpeedOp`, `ReverseOp`, `FreezeOp`, `XfadeOp`, `TitleOp`, `LoudnormOp`, `DuckOp`, `ExposureOp`) in `creative/rendering/ir.py` |
| Duration algebra | integer microseconds — trim/speed/reverse/freeze/xfade have explicit formulas; no float drift |
| Purity | `compile_lane`, `compile_measure` are pure and golden-tested; `lane_ir_from_project` bridges packs' `Project` IR to lane IR |
| Process policy | one process per call, no shell, one timeout, binary allow-list (`override → NEXUS_FFMPEG_BIN → PATH → imageio-ffmpeg`) |
| Publication | `.<name>.part.<ext>` → atomic rename; `overwrite=False` by default |
| Evidence | `probe_video` + `sha256_file` on the published artifact; a run that cannot probe fails with `LaneExecutionError` |
| Gates | `test_rendering_lane_boundary.py`: no ML imports, import allow-list, no zone cross-over, **exactly one** `subprocess` site, never `shell=True` |

The lane is deliberately the *only* place in the creative tree that spawns a process (`test_slideshow_adapter_boundary.py::test_only_the_render_lane_spawns_a_process`).

## 7. Speech, captions, and offline translation

- `CaptionEnginePort` is the seam; `creative/caption/unavailable_adapter.py` is the fail-closed default (typed `caption_profile_unavailable`, never silent degradation).
- `WhisperLocalCaptionEngine` (extra `[speech]`, CTranslate2 int8, no torch) implements `transcribe`, `align_words`, `diarize`, `translate_local`; offline translation is the `[translate]` extra (argos-translate).
- Pure formatters (`srt`, `vtt`, `ass`) live in the caption pack, including RTL/bidi handling with Vazirmatn styling for Persian — text layout is data, not a rendering process.

## 8. How to verify this document

```bash
# inventory (expect: 9 builtin packs, 83 pack ops, 94 runtime ops; CLI == builders)
python - <<'PY'
from nexus_ai_agent.cli import _packs_registry
print(len(_packs_registry().runtime_registry.list_operations()))
PY
from nexus_ai_agent.creative.packs.runtime import build_runtime_registry
print(len(build_runtime_registry().list_operations()))   # 94
nexus packs list          # pending counts per pack (§4 table — all 0)
nexus packs verify <id>   # every finding, not a summary
pytest -q tests/architecture tests/unit/test_caption_pack.py tests/unit/test_rendering_lane.py
pytest -q tests/unit/test_creative_render_jobs.py tests/unit/test_creative_surface.py
```

## 9. The one-shot Telegram surface (task-166, 2026-09-24)

`/edit`, `/caption`, `/grade` are live commands on the canonical chain:

`Telegram → creative_surface (mapper + staging) → JobQueuePort (idempotency
key = message identity) → worker ``creative_render`` → packs runtime registry
→ CommandBus (typed op, idempotency-keyed) → render lane (allow-listed FFmpeg)
→ measured artifact → translated completion notify.`

- Surface ops are exactly the honestly-executable matrix: `edit trim|speed|reverse`,
  `grade exposure|proxy|otio`, `caption transcribe`. The mapper (and the worker
  map) refuses `lut` — no shipped `.cube` assets and no lane LUT op — and
  `burnin` — no subtitles instrument in the lane IR. Both are refused typed, at
  the surface, never faked (see ADR 0006 for the same anti-silent-degradation
  rule as §7).
- Every user-visible string comes from the i18n catalog (`creative.*` keys in
  all 15 locales); a raw key never reaches Telegram.
- Verification: `tests/unit/test_creative_render_jobs.py` renders real
  two-second clips through the whole chain with the imageio-ffmpeg binary;
  `tests/architecture/test_creative_channels.py` ratchets the wiring.

## 10. Role authority on the Workbench HTTP surface (2026-11-30)

The Stage 5 vertical slice is reachable over HTTP at
`/api/studio/v2/workbench/*` (`api/studio_workbench_api.py`). That surface seals
provenance passports, so *who the caller is* is a capability decision, not a
presentation detail — and the request is the one place that answer may never come
from.

**The ladder.** `studio_viewer` < `studio_operator` < `studio_admin`
(`api/studio_role_gateway.py::STUDIO_ROLES`, ordered least → most authority;
`ROLE_ALIASES` accepts the bare spellings `viewer`/`operator`/`admin`). Only
`studio_operator` and `studio_admin` may seal a passport; `studio_viewer` is
refused with 403 at the surface *and* again by Law R31 inside the orchestrator's
write lock.

**Where a role comes from.** The server binds it: `NEXUS_STUDIO_ACTOR_ROLES_JSON`
(per-actor map) falling back to `NEXUS_STUDIO_CALLER_ROLE`, default
`studio_operator`, for the actor named by `NEXUS_STUDIO_CALLER_ACTOR_ID` (default
`studio-session`). `X-Studio-Caller-Role` is an unsigned client header — it may
only *restate* the bound role, never raise it. The request body names **no**
identity whatsoever: `actor_id` and `actor_role` are not fields of
`VerticalSliceRequest`, and a client that still sends them is refused with `422`
by the strict model rather than quietly ignored. Nothing in a request can promote
its own sender, because a request can no longer say who sent it.

**The one elevation path, and it is off by default.** With no
`NEXUS_STUDIO_GATEWAY_ROLE_KEY` configured, `authorize_role_elevation()` returns
`None`, the `X-Studio-Role-Signature` header is never parsed, and no request can be
elevated — the deployment is *operator-only* and that is the posture we expect most
deployments to keep. A deployment that genuinely needs elevation provisions a
dedicated gateway key held by **one** trusted gateway (a reverse proxy or identity
broker, never a browser or an API client), and that gateway issues a
single-use assertion:

| Property | Rule |
|---|---|
| Key | ≥ 32 bytes, ≥ 16 distinct byte values, constant-time-proven different from every other configured secret — otherwise 503, never a weaker mode |
| Wire format | `X-Studio-Role-Signature: v2.<base64url(payload)>.<hex HMAC-SHA256>`, decoded with a strict base64url decoder (exactly one spelling per byte string) |
| Payload | RFC 8785 (JCS) canonical bytes of exactly `{actor_id, aud, exp, iat, nonce, role}`, `aud == "nexus-studio"` |
| Lifetime | `exp - iat` ≤ 300 s, `iat` ≤ 30 s ahead of the server; every instant is an `int` of nanoseconds from `time.time_ns()`, so no boundary is ever decided in binary64 |
| Binding | the assertion names the actor making the request and a role that actor already holds in the gateway directory |
| Store | an operator-configured SQLite file (`NEXUS_STUDIO_ROLE_GATEWAY_DB`) — no temporary-directory default, `:memory:` refused, otherwise 503 |
| Single use | the nonce is spent in that durable ledger under `BEGIN IMMEDIATE` and pruned once it can no longer be accepted (at most 360 s after validation: 30 s lead + 300 s lifetime + 30 s prune skew), so a restart or a second worker cannot re-open the window |
| Post-lock reads | waiting for the write lock is unbounded, so the clock, the persisted clock high-water mark (a backwards clock answers 503), the validity window and the directory grant are all read *after* the lock is held; the nonce is touched last, so a refused request never burns it |
| Scope | exactly one request — elevation is never cached, the actor's `ACTIVE` row is re-read inside the write lock *before* the nonce is spent (Invariant 17), and the grant is proven **once more** immediately before the passport is sealed, so a revocation mid-flight refuses the call (403 withdrawn, 404 vanished) and leaves nothing sealed |

The predecessor scheme (an HMAC over `f"{actor_id}:{role}"` keyed by the shared
dashboard token) is **removed, not deprecated**: its key was the credential every
Studio client already held, so any client could mint `studio_admin`, and the payload
carried no audience, expiry or nonce. Same anti-silent-degradation rule as §7 and
ADR 0006 — a boundary that cannot be enforced is refused, never approximated. The
key trust model, blast radius and the revoke-then-rotate procedure live in
[`SECURITY.md`](SECURITY.md) §5a; the decision is in
[`../DECISION_LOG.md`](../DECISION_LOG.md) (2026-11-30).

**Verification**

```bash
# 130 gateway tests (real SQLite, real HMAC, a real contended write lock) + the
# 79-test Workbench API suite
pytest -q tests/unit/test_studio_role_gateway.py tests/unit/test_studio_workbench_api.py   # 209 passed
# both modules are held at 100% line+branch by the Stage 5 floor step in CI
# the A-family mutants (A01-A26) in the campaign below must all report VALID_KILL
python scripts/run_stage5_workbench_memory_mutations.py   # expect 101/101
```

If a number here disagrees with the output, the document is wrong — fix it in the same PR that changed the code (rule in [`../README.md`](../README.md)).
