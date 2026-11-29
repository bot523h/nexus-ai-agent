# L0–L4 Operation Capability Maturity Model

> **Authority.** This page is *explanatory*. The one definition of the ladder is
> `src/nexus_ai_agent/nagar/truth.py::LADDER`, and the one distribution of levels
> is the generated projection (`OPERATION_TRUTH.json`, rendered to
> `L0_L4_MATURITY.md` at the repository root and to this directory's companion
> page). No level token in any other document is portable here: if a sentence
> below disagreed with `LADDER`, the sentence would be the defect, not the code.
> `tests/unit/nagar/test_l4_proof_engine.py::test_the_maturity_doc_states_the_canonical_ladder`
> fails if this page stops quoting `LADDER` verbatim.

## 1. Maturity Level Definitions

The five levels, quoted verbatim from `truth.py::LADDER`:

* **L0** — design: a contract exists — the row appears in the product catalogue (docs/NAGAR_70_OPERATIONS_TDD.md pack tables) or a registered OperationSpec
* **L1** — code: registered in build_runtime_registry() and domain-ready (typed input model with extra="forbid", a named non-lambda handler, deterministic=True)
* **L2** — reachable: a live user-facing entrypoint (Telegram command → worker map, or /slideshow service) names the operation
* **L3** — operational: L2 and executable proof — the test suite executes the operation (dispatch/handler/service call sites) or the recorded proof registry carries an execution proof for it
* **L4** — production-like: L3 and a recorded artifact proof and a production-like measurement; NO repository source defines or measures production-like today, so this engine never emits L4

**Why this page shows no L4 count.** `L4` is defined, and the L4 proof engine
(`src/nexus_ai_agent/nagar/l4_proof_engine.py`) implements the ten acceptance
gates, the GUM threshold logic and the durable evidence recorder that a *claim*
of L4 has to satisfy. What the engine does not do is assert L4 for an operation
on its own authority: `truth.py` records the reason verbatim —
_"no repository source defines or measures a production-like level; recording L4
would be an unsourced claim"_ — and the projection therefore emits no L4 row.
Certification is a recorded, executable result
(`nagar/l4_golden_certification.py`), never a hand-written level.

---

## 2. Evidence Classification Rules

Every operation record is mapped to an evidence class, and the class is
*recomputed* — it is never stored as a claim:

1. **`VERIFIED`** — registered in `build_runtime_registry()`, the handler is a
   named callable, the input model enforces `extra="forbid"`, and the suite
   executes the operation. Only a recomputation may say how many operations
   qualify; the projection is the record.
2. **`MISSING`** — documented in `docs/NAGAR_70_OPERATIONS_TDD.md` but absent
   from `build_runtime_registry()`. No mock or fake stub is created for it.
3. **`INFERRED`** — registered by name but without direct execution proof.
4. **`BLOCKED`** — execution or registration is blocked by an architectural
   conflict (e.g. `BLOCKED_BY_CONTRACT_RECONCILIATION`).

The counts that used to be typed into this section are **removed on purpose**:
a number in prose is a number nobody recomputes. Read them from
`OPERATION_TRUTH.json` (or the rendered root `L0_L4_MATURITY.md`), which the
truth gate (`python -m nexus_ai_agent.nagar --check`) re-derives from source on
every CI run.

---

## 3. Where the distribution lives

| Artifact | Role |
|---|---|
| `src/nexus_ai_agent/nagar/truth.py::LADDER` | the only definition of L0–L4 |
| `OPERATION_TRUTH.json` | the generated projection, including per-operation `maturity.token` |
| `L0_L4_MATURITY.md` (repository root) | the generated per-operation table, rendered from the projection |
| `docs/L0_L4_MATURITY.md` (this page) | the explanation and the promotion gates |
| `python -m nexus_ai_agent.nagar --check` | the gate: stored JSON and every generated page must equal a fresh recomputation |

---

## 4. Promotion Criteria: Advancing from L0 to L4

The gates below are the *mechanical* form of `LADDER`: each level names the
evidence a promotion has to carry, and the L4 gate is the only one the engine
certifies rather than infers.

```mermaid
flowchart LR
    L0[L0 design] -->|OperationSpec / catalogue row| L1[L1 code]
    L1 -->|registrar + typed model + deterministic handler| L2[L2 reachable]
    L2 -->|entrypoint names it| L3[L3 operational]
    L3 -->|artifact proof + production-like measurement| L4[L4 production-like]
```

### L0 -> L1 (code gate)
- A typed input model with `model_config = ConfigDict(extra="forbid")`.
- A named (non-lambda) handler registered in `build_runtime_registry()` with
  `deterministic=True`.
- Permission level assignment (Level A Immediate, Level B Reversible, Level C
  Confirmation, Level D Denied).

### L1 -> L2 (reachability gate)
- A live user-facing entrypoint names the operation: the Telegram command →
  worker map, or the `/slideshow` service.
- The pack is composed in `nexus_ai_agent.creative.packs.runtime.COMPOSITION`
  and `composition_issues()` returns no findings.

### L2 -> L3 (execution gate)
- The suite *executes* the operation (dispatch / handler / service call site),
  or the recorded proof registry carries an execution proof for it.
- Immutability: the input is unchanged after execution.
- Determinism: identical input yields byte-identical output or the same
  SHA-256.

### L3 -> L4 (production-like gate)
This is the gate `nagar/l4_proof_engine.py` implements, and it is fail-closed:

- Ten acceptance gates `G1_SURFACE_REACHABLE` … `G10_DEPLOYABLE_USER_OBSERVABLE`,
  all evaluated in order (a partial set is a refusal, not a pass).
- A recorded artifact proof and a *production-like* measurement
  (`L4ProductionTelemetryRecord`), with the GUM expanded uncertainty applied to
  the threshold in the direction the metric declares: `MIN` requires
  `value − U ≥ τ`, `MAX` requires `value + U ≤ τ`, and an interval that
  **straddles** `τ` yields `UNOBSERVED` / `ABSTAIN_INSUFFICIENT_EVIDENCE`
  rather than a guess.
- Cross-process reproducibility, an independent verifier `PASS`, and a sealed
  JCS HMAC that `verify_l4_claim` checks with `hmac.compare_digest`.
- A durable, crash-safe evidence record (`DurableL4EvidenceRecorder`, SQLite
  WAL + `BEGIN IMMEDIATE`) that exports the JSON the operation proof registry
  consumes.

`nagar/l4_golden_certification.py` exercises this gate end to end: it certifies
twelve L3 operations and the three NOW-wave colour operations
(`color.white_balance`, `color.hdr_tonemap`, `color.deband_denoise`) through
W0+W1+W2+W3, and a certificate that fails any gate carries its failure reasons
instead of a level.

### L3 -> L4 (Surface Verification Gate)
- Pure request mapping in `CreativeSurfaceMapper` (e.g., `bot/creative_surface.py`).
- Durable job queue registration with message-anchored idempotency key.
- Worker execution lane routing to render lane / ffmpeg executor.
- User feedback localized through `i18n` catalog (no raw error keys).

---

## 5. Playground Marketplace — L4 SURFACE_PROVEN (Wave 6)

The PUBG-style on-demand appearance marketplace
(`nexus_ai_agent.creative.playground_marketplace`) is a distinct studio
surface tracked outside the 80-operation Nagar universe above, so this
section does not alter that distribution. As of Wave 6 the marketplace
surface is **L4 SURFACE_PROVEN**.

**Surfaces (user-reachable), two distinct entrypoints:**

1. **The L4 Verifier CLI** —
   `python -m nexus_ai_agent.creative.playground_marketplace.studio_api_and_l4_verifier verify --workspace <dir>`
   (env `NEXUS_STUDIO_SIGNING_KEY`, >= 32 bytes). An independent
   verification harness: it runs the full acceptance chain headlessly —
   6 canonical signed packs (RFC 6962 / HMAC) → chunked HTTP 206 install
   into a device CAS store → signed device handoff token → resolver
   `RESOLVED` against active packs → MORPHEUS appearance synthesis →
   PROMETHEUS counterfactual branch evaluation → MP4/WAV/PNG/passport
   artifacts sealed with HMAC → quarantine verification. Exit code 0 with
   `"passed": true` is the seal this document tracks. The CLI does **not**
   require, and does not exercise, the HTTP deployment — it is a proof
   oracle, not a service.

2. **The authenticated FastAPI surface** — the marketplace router
   (`studio_api_and_l4_verifier.py`) and the NEF federation bridge
   (`federation_bridge.py`) are **mounted in the canonical application**
   (`nexus_ai_agent.api.app.app`, the object uvicorn serves) under
   `/api/playground-marketplace`. Like the rest of the Studio API these
   routes sit behind `require_studio_caller` (bearer dashboard gate):
   `503` when the deployment has no `NEXUS_DASHBOARD_TOKEN` configured,
   `401` for missing/wrong credentials before any request validation,
   and no anonymous path. The surface serves the catalog, the packs and
   their assets (full `200` / ranged `206` bytes / `416`), the device
   gate, revisions, the counterfactual `evaluate` lane, the passport
   verifier, and `/federation/verify` — a deterministic NEF readiness
   attestation for the marketplace's two dependency lanes
   (MORPHEUS `nagar.morpheus.identity.v1`, PROMETHEUS
   `nagar.prometheus.governance.v1`), digested with RFC 8785 canonical
   JSON. Mounting is pinned in `tests/integration/test_api_gate_inventory.py`
   (the `playground-marketplace-bearer` surface) and proven end to end in
   `tests/creative/playground_marketplace/test_api_app_wiring.py`
   (401 unauthenticated / 503 unconfigured / 200 and 206 authenticated
   through the mounted application).

The CLI proves the acceptance chain; the HTTP surface exposes it. Neither
subsumes the other, and both fail closed.

**Evidence (all executable, in-repo):**

- Integration chain through the public package surface:
  `tests/creative/playground_marketplace/test_playground_marketplace_e2e.py`.
- Mounted-application wiring tests (401/503 fail-closed, 200/206 live
  bytes, NEF `/federation/verify` attestation):
  `tests/creative/playground_marketplace/test_api_app_wiring.py`.
- Router-level contract tests (range semantics, evaluation, passport):
  `tests/creative/playground_marketplace/test_studio_api_and_l4_verifier.py`.
- Package coverage: **>= 99% line and branch** (356 tests pass; package
  total 2845/2853 lines = 99.72%, 750/754 branches = 99.47%).
- Mutation campaign:
  `tests/creative/playground_marketplace/test_playground_marketplace_mutation_campaign.py`
  — **60/60 mutants killed** (M001–M060, 12 per module across
  appearance_catalog, appearance_resolver, device_pwa_installer,
  prometheus_studio_bridge, studio_api_and_l4_verifier); runs in the
  `execution-core-mutations` job, detached in a git worktree.
- N=3 fresh-directory benchmark:
  `scripts/benchmark_wave6_playground_marketplace.py` with the report
  bound to the commit SHA in `docs/audits/benchmarks/`.
