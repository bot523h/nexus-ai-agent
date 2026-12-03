# Documentation Map

Single index for everything under `docs/`. If a document is not listed here it either lives in
`docs/history/` (archived, superseded) or it is a defect — `tests/unit/test_docs_integrity.py`
fails on an unindexed file, a broken relative link, an unbalanced Mermaid fence, or leftover
placeholder text.

**Front door:** [`architecture.md`](architecture.md). **How this map works:**
[ADR 0001](architecture/adr/0001-docs-as-code-layout.md) (layout) ·
[ADR 0002](architecture/adr/0002-docs-as-code-enforcement.md) (what is enforced, and what waits).

---

## Architecture (living views — updated in place)

| Document | What it is |
|---|---|
| [architecture.md](architecture.md) | Front door: the system in one picture + the reading order. |
| [architecture/OVERVIEW.md](architecture/OVERVIEW.md) | C4 context & container views, stakeholders, the five quality attributes, frozen constraints, deployment topologies. |
| [architecture/PRODUCT_FRAME.md](architecture/PRODUCT_FRAME.md) | The product frame: NEXUS is an app with a living core and Telegram is one channel adapter — rules for every agent, reproducible coupling evidence, the F0–F3 migration ladder (owner direction; decision record pending). |
| [architecture/OVERVIEW.fa.md](architecture/OVERVIEW.fa.md) | خلاصهٔ فارسی و نقشهٔ مسیر مطالعه (navigation summary; English wins on conflict). |
| [architecture/MODULE_MAP.md](architecture/MODULE_MAP.md) | Layer diagram, package inventory, boundary laws → the tests that enforce them, extension recipes. |
| [architecture/RUNTIME_FLOWS.md](architecture/RUNTIME_FLOWS.md) | Message, slideshow, canonical schema-2 trim, render-lane, checkpoint, migration, and webhook flows — each with its failure contract. |
| [architecture/CREATIVE_STUDIO.md](architecture/CREATIVE_STUDIO.md) | Nagar: capability model, permission ladder, packs, activation gap, TDD coverage ledger, render lane. |
| [architecture/CREATIVE_DIRECTION.md](architecture/CREATIVE_DIRECTION.md) | Nagar product direction: the intent-first backbone loop, the first vertical slice (single-project intent loop), deferred capabilities and their triggers. |
| [architecture/COMMAND_CAPABILITY_CONTRACT.md](architecture/COMMAND_CAPABILITY_CONTRACT.md) | Nagar Gate 2: canonical command envelope, authorization/capability/policy/reference pipeline, idempotency, revision, and evidence limits. |
| [architecture/ENGINE_FEDERATION.md](architecture/ENGINE_FEDERATION.md) | Engine Federation (NEF): contract layer, deterministic DAG compiler, real-compute adapters for eight engines plus seven packs, three-tier master verifier, sealed passports, the CLI/API/Python reachability surfaces, and the laws R32–R35 with their enforcing tests. |
| [architecture/CREATIVE_INTELLIGENCE.md](architecture/CREATIVE_INTELLIGENCE.md) | Creative Intelligence Plane: the Typed Creative IR, semantic roles and checkable constraints, Merkle content-addressed identity, and the boundary that keeps the plane from ever executing. |
| [architecture/LIVING_INTELLIGENCE_ROADMAP.md](architecture/LIVING_INTELLIGENCE_ROADMAP.md) | Proposed direction (owner review pending): the Living Core — persistent self-ledger, measured self-model, vital signs, provenance-tagged memory, verifier-gated learning — with evidence table, ten phases, exit evidence, aliveness metrics and the honest-claims policy. |
| [architecture/LIVING_INTELLIGENCE_ROADMAP.fa.md](architecture/LIVING_INTELLIGENCE_ROADMAP.fa.md) | خلاصهٔ فارسی نقشهٔ راه هوش زنده (English wins on conflict). |
| [architecture/SELF_CHARTER.md](architecture/SELF_CHARTER.md) | Living Core Phase 1: the immutable charter, the append-only hash-chained Self-Ledger, fail-closed boot, the human-only amendment door, honest limits, acceptance evidence. |
| [architecture/PROVENANCE_LEDGER.md](architecture/PROVENANCE_LEDGER.md) | The causal ledger (Project Graph journal): tamper-evident recording of every durable job transition, and the Artifact Passport — the read-only, fail-closed projection that reconciles chain vs. authority and re-measures artifacts. |


| [architecture/JOB_LIFECYCLE.md](architecture/JOB_LIFECYCLE.md) | Canonical job lifecycle: chain, state machine with owners+invariants, side-effect boundary, artifact verification contract, retry/failure semantics, Result chain. |
| [architecture/EXECUTION_CORE.md](architecture/EXECUTION_CORE.md) | NEXUS V1 execution core: the four-verb provider-neutral contract, authority laws, identity separation, staging/publication boundary, and the I1–I10 invariant matrix. |
| [architecture/NAGAR_MATHEMATICAL_ENGINEERING_DOCTRINE.md](architecture/NAGAR_MATHEMATICAL_ENGINEERING_DOCTRINE.md) | Normative doctrine: the four layers (contract/execution/measurement/evidence), the eight-part scientific contract, JCGM GUM uncertainty and nonlinear sensitivity, why confidence is not probability, verify-before-publish ordering, the earned-status ladder, and the single-authority rule. |
| [architecture/VAULT_CONCURRENCY_CONTRACT.md](architecture/VAULT_CONCURRENCY_CONTRACT.md) | Personal Cloud Vault concurrency contract: identity (lease token, version id, chunk generation, ETag) instead of equality, no unconditional lease/fence delete, ownership-bound rollback, bucket-clock deadlines, the audio mirror of the same rule, and the mutants that pin each clause. |
| [architecture/AUDIO_DSP_MEASUREMENT_PROTOCOL.md](architecture/AUDIO_DSP_MEASUREMENT_PROTOCOL.md) | The stated DSP measurement protocol: BS.1770 block/hop/gate constants and the K-weighting correction, the periodic-Hann STFT window and its WOLA normalisation, HPSS kernel parity, de-esser band edges, the independent-meter cross-check, and the five things the protocol explicitly does not cover. |
| [architecture/OMEGA_SESSION_HANDOFF.md](architecture/OMEGA_SESSION_HANDOFF.md) | Bootstrap source for the next OMEGA session: final SHA and CI evidence, the full commit list, per-module coverage and mutation counts, forward-task status with the two out-of-zone handoff contracts, known open items with verification tiers, environment reproduction (snapshot reset, venv, ruff pin, FFmpeg resolution) and the DO-NOT list. |
| [W5 storage and local backup contract](architecture/W5_STORAGE_AND_BACKUP_CONTRACT.md) | W5 blob publication, local encrypted SQLite drill, threat boundaries, guarantees, and outstanding recovery gates. |
| [architecture/DATA_AND_STORAGE.md](architecture/DATA_AND_STORAGE.md) | Every store, application-owned identity, Alembic chain, retention, portability, and what never enters a store. |
| [architecture/SECURITY.md](architecture/SECURITY.md) | Trust boundaries, STRIDE threat → control → evidence table, P0 audit follow-through, review checklist. |
| [architecture/OBSERVABILITY.md](architecture/OBSERVABILITY.md) | Structured events, metric policy, health semantics, inspection commands, the short alert list. |
| [architecture/TRACING.md](architecture/TRACING.md) | Opt-in LangSmith tracing: the switch, the fail-closed bootstrap, the connectivity smoke, honest limits. |
| [architecture/TESTING.md](architecture/TESTING.md) | Test taxonomy, the four gates, determinism rules, baseline numbers, honest gaps. |
| [architecture/PORTS.md](architecture/PORTS.md) | The six hexagonal ports, their invariants and their signature tests. |
| [architecture/REQUEST_QUEUE.md](architecture/REQUEST_QUEUE.md) | The cancellation boundary between the in-memory LLM request queue and the durable execution core: each surface's authority and identity model, and the no-cross-subsystem-leak audit note. |
| [architecture/REFERENCES.md](architecture/REFERENCES.md) | The external standards followed (C4, arc42, MADR 4.0, fitness functions, docs-as-code, STRIDE) and what was deliberately not adopted. |
| [architecture/DATA_LIFECYCLE.md](architecture/DATA_LIFECYCLE.md) | Data lifecycle contract: stages, retention, checkpoint schemas, the forbidden operation journal. |
| [architecture/RETENTION_DECISION.md](architecture/RETENTION_DECISION.md) | Retention policy decision record (30-day resumability window, circuit breaker). |
| [architecture/LLM_PROVIDERS.md](architecture/LLM_PROVIDERS.md) | Provider chain, cooldowns, anti-retry-storm rule, strict-privacy flag. |
| [architecture/KNOWLEDGE_RETRIEVAL.md](architecture/KNOWLEDGE_RETRIEVAL.md) | Local-first LlamaIndex knowledge retrieval: adapter-only confinement, verified-evidence search semantics, derived rebuildable store, failure taxonomy, honest limitations. |
| [architecture/DURABLE_PROJECT_STATE.md](architecture/DURABLE_PROJECT_STATE.md) | Durable Studio project/revision lifecycle (task-282): immutable content-addressed revisions, the compare-and-swap head pointer, the reuse of the single storage schema + CommandBus, and the restart/CAS evidence. |
| [architecture/DEFERRED_WIRING_AND_PIN.md](architecture/DEFERRED_WIRING_AND_PIN.md) | Two deferred items with evidence and owner decisions: the AssetVersion producer wiring (cross-zone, task-266) and the schema-2 canonical revision pin (D-0038 residual — the canonical lane is already pinned; the model-level fix breaks the IBPC lane). |
| [architecture/adr/README.md](architecture/adr/README.md) | Doc-layer decision index + rules. |
| [architecture/adr/template.md](architecture/adr/template.md) | MADR 4.0-lite template (Confirmation section mandatory). |
| [architecture/adr/0001-docs-as-code-layout.md](architecture/adr/0001-docs-as-code-layout.md) | Documentation layout: living views + one index + language policy. |
| [architecture/adr/0002-docs-as-code-enforcement.md](architecture/adr/0002-docs-as-code-enforcement.md) | Enforce documentation in Python now; Node toolchain on a recorded trigger. |
| [architecture/adr/0003-mermaid-flowchart-for-c4-views.md](architecture/adr/0003-mermaid-flowchart-for-c4-views.md) | Express C4 views with Mermaid `flowchart`. |
| [architecture/adr/0004-board-schema-2.md](architecture/adr/0004-board-schema-2.md) | Coordination board schema 2: prerequisites, acceptance criteria, history split. |
| [architecture/adr/0013-three-layer-operation-truth.md](architecture/adr/0013-three-layer-operation-truth.md) | Decoupling Product Catalog, Runtime Registry, and Executable Surface. |
| [architecture/adr/0005-canonical-command-capability-contract.md](architecture/adr/0005-canonical-command-capability-contract.md) | Canonical command and capability contract: versioning, location, and reconciliation. |
| [architecture/adr/0006-capability-pack-trust-root.md](architecture/adr/0006-capability-pack-trust-root.md) | Capability packs get an explicit trust root (Ed25519, offline, fail-closed). |
| [architecture/adr/0007-multisource-referee-exit-codes.md](architecture/adr/0007-multisource-referee-exit-codes.md) | The overlap referee reports unverifiable data as exit 2, not as a pass. |
| [architecture/adr/0008-canonical-identity-arbitration.md](architecture/adr/0008-canonical-identity-arbitration.md) | One authority per identity, one durable lineage; dispositions for competing open PRs. |
| [architecture/adr/0011-restricted-shell-flag-grammar.md](architecture/adr/0011-restricted-shell-flag-grammar.md) | The restricted shell validates a declared argument grammar, not a forbidden-option list. |
| [architecture/adr/0012-local-first-llamaindex-retrieval.md](architecture/adr/0012-local-first-llamaindex-retrieval.md) | Knowledge-retrieval docs: living view + law R22 fitness test (behaviour record lives in DECISION_LOG D-0030). |
| [architecture/TRUST_CONTROL_PLANE.md](architecture/TRUST_CONTROL_PLANE.md) | Trust/truth domains A–E: interfaces, authorities, non-bypass guards, honest status. |
| [architecture/SEC4_EGRESS_GATE_DESIGN.md](architecture/SEC4_EGRESS_GATE_DESIGN.md) | SEC-4 unified provider-egress gate — DESIGN ONLY: the ungated `/ai`→Gemini path (evidence), the full first-party egress inventory, the single-authority `EgressGate` architecture, a staged migration plan, adversarial test definitions, and the five OPEN owner decisions. No runtime change. |
| [architecture/TRUTH_DOCTOR.md](architecture/TRUTH_DOCTOR.md) | The repo-truth authority (law R16): one pure-stdlib scanner for version lock-step, docs index/link integrity, boundary-law→test resolution, documentation claim witnesses, and truthy-default verdict reads — with its finding codes and honest limits. |

## Product (living view — updated in place)

| Document | What it is |
|---|---|
| [product/NAGAR_ONE_PRODUCT_CONTRACT.md](product/NAGAR_ONE_PRODUCT_CONTRACT.md) | The NAGAR-ONE product frame: what the product is (Studio, not Telegram), the two non-negotiable laws (Intent ≠ Authority; one authority per responsibility), the target architecture chain, the traceability requirement, Stage 0–3 scope, and permitted artifact downloads. |

## Overnight (dated engineering record — one-night session)

| Document | What it is |
|---|---|
| [overnight/RECON.md](overnight/RECON.md) | Live read-only reconnaissance of `main` @ `e5b326b` with file:line evidence (what exists, what is absent). |
| [overnight/MODEL_OPTIONAL.md](overnight/MODEL_OPTIONAL.md) | The additive model-optional cognition boundary: contract, invariants, Model Kill Test, honest limits. |
| [overnight/RESEARCH.md](overnight/RESEARCH.md) | Dated deep-research record: each source → finding → decision → Nagar impact. |
| [overnight/COGNITION_CONVERGENCE.md](overnight/COGNITION_CONVERGENCE.md) | One path from model cognition to execution: gateway, registry-derived authority, fail-closed selection, mechanical anti-bypass gates, honest limits. |
| [overnight/FREE_TEXT_SLICE.md](overnight/FREE_TEXT_SLICE.md) | The Gate-C vertical slice: free text → typed proposal → registry → CommandBus → verified `timeline.trim` artifact, with the adversarial matrix and honest limits. |

## Authoritative records

| Document | What it is |
|---|---|
| [DECISION_LOG.md](DECISION_LOG.md) | **The** architecture decision log. When any summary disagrees with it, this file wins. |
| [../ROADMAP_STATUS.md](../ROADMAP_STATUS.md) | Living roadmap status with per-wave commit anchors. |
| [../REQUIREMENTS_LEDGER.md](../REQUIREMENTS_LEDGER.md) | PR1/PR2/PR3 checkpoint-lifecycle requirements ledger. |
| [../AGENTS.md](../AGENTS.md) | Multi-agent coordination contract + current board summary. |
| [NAGAR_70_OPERATIONS_TDD.md](NAGAR_70_OPERATIONS_TDD.md) | Phase 6 (Nagar creative studio) technical design baseline — 71 operation ids. |
| [../OPERATION_CONTRACT_MATRIX.md](../OPERATION_CONTRACT_MATRIX.md) | **Live** operation contract matrix, generated by `python -m nexus_ai_agent.nagar --docs` from [`../OPERATION_TRUTH.json`](../OPERATION_TRUTH.json) (114-operation universe: catalogue 70, runtime registry 94, executable surface 9). |
| [OPERATION_CONTRACT_MATRIX.md](OPERATION_CONTRACT_MATRIX.md) | Dated 2026-09-24 Mission-B snapshot (registry 57) kept for history; the live matrix is the row above. |
| [RECONCILIATION.md](RECONCILIATION.md) | Dated 2026-09-24 snapshot: Product Catalog (70) vs Runtime Registry (57) vs Executable Surface (9). Live view: [`../RECONCILIATION.md`](../RECONCILIATION.md). |
| [L0_L4_MATURITY.md](L0_L4_MATURITY.md) | Nagar operation capability maturity model (L0 Not Implemented to L4 Surface Proven). |
| [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md) | End-user guide: bring any NEXUS database to the Alembic head. |
| [MISSION1_EFFECT_FENNING_ARCHITECTURE.md](MISSION1_EFFECT_FENNING_ARCHITECTURE.md) | MISSION 1: External side-effect fencing (P0) — attempt identity, artifact collision sidecars, safe retry boundary. |
| [MISSION3_QUEUE_OWNERSHIP_ARCHITECTURE.md](MISSION3_QUEUE_OWNERSHIP_ARCHITECTURE.md) | MISSION 3: Single queue owner enforcement (P1) — flock-based queue ownership, atomic lock files, stale lock reclamation. |
| [TASK255_PUBLICATION_HARDENING.md](TASK255_PUBLICATION_HARDENING.md) | Task-255: AttemptStaging-based publication for creative_render — queue-minted attempt identity, artifact name collision sidecar. |

## Protocols

| Document | What it is |
|---|---|
| [MULTI_AGENT_PROTOCOL.md](MULTI_AGENT_PROTOCOL.md) | Multi-agent coordination protocol (English). |
| [MULTI_AGENT_PROTOCOL.fa.md](MULTI_AGENT_PROTOCOL.fa.md) | همان پروتکل به فارسی. |

## Operations

| Document | What it is |
|---|---|
| [ops/DEPLOY_RUNBOOK.md](ops/DEPLOY_RUNBOOK.md) | Koyeb deploy runbook: preflight → deploy → smoke → rollback → incidents. |
| [ops/DISASTER_RECOVERY_RUNBOOK.md](ops/DISASTER_RECOVERY_RUNBOOK.md) | DR runbook: backup→sidecar→drill→restore chain, failure taxonomy, chaos matrix, owner dependency register. |
| [ops/deployment-koyeb.md](ops/deployment-koyeb.md) | Koyeb scale-to-zero deployment guide. |
| [ops/NEON_LIFECYCLE_RUNBOOK.md](ops/NEON_LIFECYCLE_RUNBOOK.md) | Neon/PostgreSQL lifecycle runbook. |
| [ops/r2-storage.md](ops/r2-storage.md) | Cloudflare R2 blob tier: setup + maintenance secrets. |
| [ops/b2-storage.md](ops/b2-storage.md) | Backblaze B2 blob tier (preferred for DB backups): setup, scoped key, fail-closed rules, rotation. |
| [ops/COLOR_LANE.md](ops/COLOR_LANE.md) | Color/exposure lane runbook: EV→filter mapping, hard contracts, FFmpeg-free validation, troubleshooting. |
| [ops/PACK_RUNTIME.md](ops/PACK_RUNTIME.md) | Unified pack runtime (wave 5): composition, activation gate, op-gap ledger, composition checklist for new packs. |
| [ops/RUNBOOK_HARDENING.md](ops/RUNBOOK_HARDENING.md) | Runbook hardening pass (wave-4 step 8): boundary conditions, failure modes, operator knobs. |
| [ops/KNOWLEDGE_RETRIEVAL_RUNBOOK.md](ops/KNOWLEDGE_RETRIEVAL_RUNBOOK.md) | Knowledge retrieval runbook: configuration, status meanings, recovery (corrupt store, interrupted run, root rotation), safety notes. |

## Examples

| Document | What it is |
|---|---|
| [examples/KNOWLEDGE_RETRIEVAL.md](examples/KNOWLEDGE_RETRIEVAL.md) | Copy-paste knowledge-retrieval CLI examples: index, verified search, defined empty states, fail-closed errors. |

## Audits (dated, immutable records)

| Document | What it is |
|---|---|
| [benchmarks/wave8_l4_and_allen_afbcb37c8b4d.md](benchmarks/wave8_l4_and_allen_afbcb37c8b4d.md) | **Current** N=3 latency benchmark ([JSON](benchmarks/wave8_l4_and_allen_afbcb37c8b4d.json) + Markdown) for Wave 8 L4 Canary/Replay & Allen Interval Algebra bound to clean HEAD `afbcb37c8b4d` (`worktree_dirty=false`, `DETERMINISTIC_CANARY_REPLAY`, `live_multi_region_cluster_verified=false`, `D0..D12` hardened + Python 3.10 parity): real-runtime K=5 deterministic replay via `StudioUnifiedAuthorityBridge` (`28.5 ms`), Wald SPRT + W_1/KS + distinct 1h/6h SLO burn + signed telemetry gate (`0.64 ms`), 94-op strict Pydantic contract registry (`1.51 ms`), 3-phase SQLite WAL (`synchronous=FULL`) dual-control L4 certification with `0o600` persistent Ed25519 + HMAC-SHA256 keyring & fencing tokens (`141.6 ms`), 16-node O(n^3) Allen path-consistency closure (`7.66 ms`), and exact rational 6-operator trim + correlated crossfade calculus (`2.19 ms`). |
| [benchmarks/wave8_l4_and_allen_0a445869fb1b.md](benchmarks/wave8_l4_and_allen_0a445869fb1b.md) | **Previous** N=3 latency benchmark ([JSON](benchmarks/wave8_l4_and_allen_0a445869fb1b.json) + Markdown) for Wave 8 L4 Canary/Replay & Allen Interval Algebra bound to clean HEAD `0a445869fb1b` (`worktree_dirty=false`); superseded by `e7f8dd0de8cf` (`D0..D12` forensic hardening & `M73..M85` mutation closure). |
| [benchmarks/wave8_l4_and_allen_c17ed163720f.md](benchmarks/wave8_l4_and_allen_c17ed163720f.md) | **Superseded** N=3 latency benchmark ([JSON](benchmarks/wave8_l4_and_allen_c17ed163720f.json) + Markdown) for Wave 8 L4 Canary/Replay & Allen Interval Algebra bound to clean HEAD `c17ed163720f` (`worktree_dirty=false`); superseded by `0a445869fb1b`. |
| [benchmarks/wave8_l4_and_allen_e07ac716364c.md](benchmarks/wave8_l4_and_allen_e07ac716364c.md) | **Superseded** N=3 latency benchmark ([JSON](benchmarks/wave8_l4_and_allen_e07ac716364c.json) + Markdown) for Wave 8 L4 Canary/Replay & Allen Interval Algebra bound to clean HEAD `e07ac716364c`; kept for comparison. |
| [audits/STAGE5_CLOSURE_EVIDENCE.md](audits/STAGE5_CLOSURE_EVIDENCE.md) | Evidence record for the ten P0/P1 audit items closed after the Stage 5 build: the guard shipped for each, the named test that holds it, the gates (453 focused tests, 16 modules at 100% line+branch, 75/75 mutation `VALID_KILL`), and all 75 mutation anchors cited by `file:line`. |
| [audits/benchmarks/w0_w3_l4_closure_benchmark_2ce15d6af4f1.md](audits/benchmarks/w0_w3_l4_closure_benchmark_2ce15d6af4f1.md) | **Current** N=3 latency benchmark (JSON + Markdown) for the W0-W3 L4 closure workloads W1-W5 at `2ce15d6a`, measured on a clean tree (`worktree_dirty=false`): queue in-flight 75.0 ms, L4 proof seal+verify 4.1 ms, Stage 2-B outbox replay 81.7 ms, the three NOW colour operations 190.8 ms, and the 15-operation golden certification 12.20 s (it drives the other four). Read the spread, not the point estimate. |
| [audits/benchmarks/w0_w3_l4_closure_benchmark_7e0922aeccea.md](audits/benchmarks/w0_w3_l4_closure_benchmark_7e0922aeccea.md) | **Previous** N=3 benchmark of the same harness at `7e0922ae` (clean tree); superseded only by the `2ce15d6a` run above, which differs in evidence-tool registration and the removal of dead `_gcd`, not in a measured path. |
| [audits/benchmarks/w0_w3_l4_closure_benchmark_27360bffaf1d.md](audits/benchmarks/w0_w3_l4_closure_benchmark_27360bffaf1d.md) | **Superseded** N=3 benchmark whose artifact records `worktree_dirty=true`, so its numbers describe an uncommitted tree rather than `27360bffaf1d`; kept for comparison. |
| [audits/benchmarks/w0_w3_l4_closure_benchmark_cc10a493de94.md](audits/benchmarks/w0_w3_l4_closure_benchmark_cc10a493de94.md) | **Superseded** N=3 benchmark bound to `cc10a493`, kept for comparison: measured before the proof registry carried recorded evidence and before the W0-W3 mutation campaign was wired into CI. |
| [audits/benchmarks/nef_federation_benchmark_2ce15d6af4f1.json](audits/benchmarks/nef_federation_benchmark_2ce15d6af4f1.json) | **Current** N=3 raw measurements (JSON only — the script prints its table) for the NAGAR Engine Federation at `2ce15d6a`, clean tree, 0 failures: portfolio + Kahn DAG compilation over 500 nodes 61.0 ms, AETHEL/ATLAS/MORPHEUS 182.8 ms, OMEGA BS.1770-4 + CHRONOS CIEDE2000 476.1 ms, VERITAS GUM + PROMETHEUS Merkle 3.0 ms, and the two golden pipelines end to end (V1 327.9 ms, V2 358.4 ms). |
| [audits/benchmarks/nef_federation_benchmark_3946cd1f2b75.json](audits/benchmarks/nef_federation_benchmark_3946cd1f2b75.json) | **Previous** N=3 federation measurements at `3946cd1f` (clean tree); superseded only by the `2ce15d6a` run above. |
| [audits/benchmarks/nef_federation_benchmark_27360bffaf1d.json](audits/benchmarks/nef_federation_benchmark_27360bffaf1d.json) | **Superseded** N=3 federation measurements recorded without a dirtiness marker while the tree was dirty; kept for comparison. |
| [audits/benchmarks/wave6_playground_marketplace_2ce15d6af4f1.md](audits/benchmarks/wave6_playground_marketplace_2ce15d6af4f1.md) | **Current** N=3 latency benchmark (JSON + Markdown) for the PUBG-style appearance marketplace at `2ce15d6a`, clean tree (`source_head` carries no `-dirty` suffix): catalog build + RFC 6962/HMAC verification 55.5 ms, chunked HTTP-206 pack install into the device CAS store 146.4 ms, signed handoff token issue/resolve 5.8 ms, MORPHEUS appearance synthesis 49.4 ms, PROMETHEUS counterfactual seal 365.0 ms, passport re-verify 0.4 ms, and the full `verify_playground_marketplace_l4` acceptance chain 656.7 ms. States the N=3 sample bound instead of claiming a tail estimate. |
| [audits/benchmarks/wave6_playground_marketplace_a47ee3b35a08.md](audits/benchmarks/wave6_playground_marketplace_a47ee3b35a08.md) | **Previous** N=3 benchmark of the same harness at `a47ee3b3` (clean tree); superseded only by the `2ce15d6a` run above. |
| [audits/benchmarks/wave6_playground_marketplace_27360bffaf1d.md](audits/benchmarks/wave6_playground_marketplace_27360bffaf1d.md) | **Superseded** N=3 benchmark measured on a dirty tree at `27360bffaf1d`; kept for comparison. |
| [audits/benchmarks/wave6_playground_marketplace_29d127649017.md](audits/benchmarks/wave6_playground_marketplace_29d127649017.md) | **Superseded** N=3 benchmark bound to `29d12764`, kept for comparison (≈188 ms median on the pre-remediation tree). |
| [audits/benchmarks/wave6_playground_marketplace_18680ac3cd56.md](audits/benchmarks/wave6_playground_marketplace_18680ac3cd56.md) | **Superseded** N=3 benchmark bound to `18680ac3`, kept for comparison: measured before the marketplace was mounted on the canonical FastAPI surface and before the NEF federation bridge landed (≈148 ms median, pre-NEF tree). |
| [audits/benchmarks/wave7_dr_and_catalog_benchmark_922f4fcdaa33.md](audits/benchmarks/wave7_dr_and_catalog_benchmark_922f4fcdaa33.md) | **Current** N=3 latency benchmark (JSON + Markdown) for the Wave 7 multi-host DR + catalog runtime, bound to clean HEAD `922f4fcdaa33` (the Agent 3 fix-round code head: test fixes plus the passport-key scope docstring in `api/studio_production_dr_api.py`; `git diff 6f19f79d..922f4fcd -- src scripts` is that docstring only; the artifact records `worktree_dirty=false` and no `-dirty` marker): 1,000 fenced lease operations under 8-host contention (median ≈284 ms), consistent-cut snapshot + per-chunk AEAD-256-GCM/HKDF replication + clean-room restore drill (≈50 ms), the 10 portrait + 10 scene catalog operations on real pixels with verified passports (≈240 ms), all 21 OMEGA/ATLAS kernel verifications (≈3.0 s), and the five PWA offline / HTTP-206 range conformance scenarios against the shipped `sw.js` (≈389 ms). Every verdict fact (lease counts including the `fence_noop`/`release_noop` counters, 69 chunks / 12 events / 139 objects, 21 kernels, the portfolio, portrait, scene and PWA digests) is identical to the superseded `6f19f79d` run -- the two JSON reports compared equal with the timing and provenance fields removed; only wall-clock differs. States the N=3 sample bound instead of claiming a tail estimate. |
| [audits/benchmarks/wave7_dr_and_catalog_benchmark_6f19f79d475d.md](audits/benchmarks/wave7_dr_and_catalog_benchmark_6f19f79d475d.md) | **Superseded** (same verdict facts as the `922f4fcdaa33` run; only wall-clock differs) N=3 latency benchmark (JSON + Markdown) for the Wave 7 multi-host DR + catalog runtime, bound to clean HEAD `6f19f79d475d` on the merged tree (Wave 7 forward-merged with main `b347714`; the artifact records `worktree_dirty=false` and no `-dirty` marker): 1,000 fenced lease operations under 8-host contention (median ≈357 ms), consistent-cut snapshot + per-chunk AEAD-256-GCM/HKDF replication + clean-room restore drill (≈79 ms), the 10 portrait + 10 scene catalog operations on real pixels with verified passports (≈296 ms), all 21 OMEGA/ATLAS kernel verifications (≈3.3 s), and the five PWA offline / HTTP-206 range conformance scenarios against the shipped `sw.js` (≈391 ms). Every verdict fact (lease counts, 69 chunks / 12 events / 139 objects, 21 kernels, the portfolio, portrait, scene and PWA digests) is identical to the superseded run; only wall-clock differs. States the N=3 sample bound instead of claiming a tail estimate. |
| [audits/benchmarks/wave7_dr_and_catalog_benchmark_74969e074aa2.md](audits/benchmarks/wave7_dr_and_catalog_benchmark_74969e074aa2.md) | **Superseded** N=3 benchmark of the same harness measured on a dirty tree at `74969e07` — the artifact records `worktree_dirty=true` and a `-dirty` SHA because the Wave 7 sources were still uncommitted — kept for comparison (1,000 fenced lease operations under 8-host contention (median ≈249 ms), consistent-cut snapshot + per-chunk AEAD-256-GCM/HKDF replication + clean-room restore drill (≈43 ms), the 10 portrait + 10 scene catalog operations on real pixels with verified passports (≈236 ms), all 21 OMEGA/ATLAS kernel verifications (≈3.1 s), and the five PWA offline / HTTP-206 range conformance scenarios against the shipped `sw.js` (≈345 ms).); superseded by the clean-HEAD `6f19f79d` run above. |
| [audits/benchmarks/wave4_studio_e2e_benchmark_5dc56a7882b3.md](audits/benchmarks/wave4_studio_e2e_benchmark_5dc56a7882b3.md) | **Current** N=3 latency benchmark (JSON + Markdown) for the Studio execution paths, bound to `5dc56a78`: authority proof, revision pinning, rational preview readback, the full outbox cycle, DR backup/verify/restore, and the per-request `_build_runtime()` + `close()` overhead. States the N=3 sample bound instead of claiming a tail estimate. |
| [audits/benchmarks/stage5_workbench_memory_ca0d717aea9d.md](audits/benchmarks/stage5_workbench_memory_ca0d717aea9d.md) | **Current** N=3 benchmark for the Stage 5 Workbench and Memory layers after the final P0/P1 closure, bound to `ca0d717` on a clean worktree (JSON beside it): 1 000-clip rational timeline algebra (172.6 ms), BT.2020 scopes + CIE 1976 gamut (434.2 ms), Myers revision comparator (35.6 ms), vertical-slice end-to-end rendering the timeline's **full** rational duration (166.8 ms — real render → CAS write with parent-directory fsync → re-read → PSNR/SSIM/CIEDE2000/LUFS measurement → chained Merkle/HMAC passport → link-by-link re-verification), Pearl SCM + Joseph abduction with the corrected transfer matrix (59.8 ms), and the 1 000-node lineage reconciler (12.5 ms). |
| [audits/benchmarks/wave4_studio_e2e_benchmark_7134db5b0293.md](audits/benchmarks/wave4_studio_e2e_benchmark_7134db5b0293.md) | **Superseded** N=3 benchmark bound to `7134db5b`, kept for comparison: it measured paths (a)-(e) only, before the fail-closed outbox work and before the runtime-build overhead was measured. |
| [audits/L4_EVIDENCE_RECORDING_2026-11-30.md](audits/L4_EVIDENCE_RECORDING_2026-11-30.md) | **Current** L4 evidence recording: the 30-entry `OPERATION_PROOF_REGISTRY.json` (15 certified operations × `runtime_execution` + `artifact_evidence`, each re-verifiable with a deterministic non-secret key ring), the reproducible projection delta (artifact `PROVEN` 0 → 15), and why L4 stays 0 by law (invariant + gate test + `L4_UNAVAILABLE_REASON`). |
| [audits/STUDIO_WAVES_GATE_EVIDENCE_2026-11-27.md](audits/STUDIO_WAVES_GATE_EVIDENCE_2026-11-27.md) | Studio waves 1-6: durable revision pinning, the crash-safe execution outbox, exact rational preview readback and production DR — each module at 100 % line *and* branch coverage, the 50/50 mutation campaign, the N=3 benchmark bound to `7134db5b`, and the gates this sandbox could not measure. |
| [audits/AUDIT_REPORT_2026-09-21.md](audits/AUDIT_REPORT_2026-09-21.md) | Full architecture audit (P0 findings + command honesty matrix). |
| [audits/HANDOFF_ANALYSIS_2026-09-21.md](audits/HANDOFF_ANALYSIS_2026-09-21.md) | Board GC + engineered handoff analysis (agent D session). |
| [audits/REPO_HYGIENE_REPORT_2026-09-21.md](audits/REPO_HYGIENE_REPORT_2026-09-21.md) | Repository hygiene pass: docs reorganisation, release alignment, branch janitorial work. |
| [audits/COORDINATION_2026-09-21.md](audits/COORDINATION_2026-09-21.md) | Coordination record, session 01a0c54f (task-113 lint rail): claim mirrors and re-apply blobs — superseded by the live board. Archived from the repository root in the task-162 wave. |
| [audits/WAVE5_COORDINATION_01a0c5da.md](audits/WAVE5_COORDINATION_01a0c5da.md) | Wave-5 session record (branch arena/01a0c5da): zero-overlap fences, collision record and delivery evidence. Archived from the repository root in the task-162 wave. |
| [audits/STORAGE_RESILIENCE_CHECKUP_2026-09-21.md](audits/STORAGE_RESILIENCE_CHECKUP_2026-09-21.md) | Storage-resilience ten-step checkup and delivery record backing PR#43 (branch arena/01a0c58a). Archived from the repository root in the task-162 wave. |
| [audits/REPO_HYGIENE_2026-09-22.md](audits/REPO_HYGIENE_2026-09-22.md) | Janitorial wave (task-162): merged-branch deletion evidence, dated root-doc archival, zero-drift diagnostics — with reproduction commands. |
| [audits/ARCHITECTURE_DOCS_2026-09-21.md](audits/ARCHITECTURE_DOCS_2026-09-21.md) | Architecture-documentation pass (task-131): what was written, verified, and enforced. |
| [audits/WAVE1_6_VERIFICATION_LEDGER.md](audits/WAVE1_6_VERIFICATION_LEDGER.md) | Waves 1–7 verification ledger for `arena/fd837e50-nexus-ai-agent` (explicitly **not** PR #343, whose head is a different branch): the 31-commit wave window and a human review guide for the 512-file diff, per-gate results **re-measured at `f574e48`** (pack coverage ACCEPTED 9/9 at 97.65 %, chunked parity **20/20 chunks, 11 770 passed, 11 842 = 11 842** collection equivalence, the ATLAS tree run in six proven sub-chunks with 120/120 mutants killed, median/MAD benchmarks), why CircleCI reports `error` and why `ci.yml` runs only on `pull_request`, the four red CI jobs it found and fixed, and the gaps that remain — the three that no local run can close (no real GitHub Actions, three `soupsieve` advisories no published version can fix, unreadable branch protection) plus the `git diff --check` residue that is Markdown syntax. |
| [audits/WAVE5_ACTIVATION_2026-09-21.md](audits/WAVE5_ACTIVATION_2026-09-21.md) | Wave-5 activation audit: unified runtime, six packs active, coverage harness, honest 10-task forward network. |
| [audits/FORENSIC_PR40_CI_2026-09-21.md](audits/FORENSIC_PR40_CI_2026-09-21.md) | Forensic CI analysis of the red PR#40 wave-4 batch (root cause + A/B proof). |
| [audits/SESSION_PLAN_2026-09-21_01a0c506.md](audits/SESSION_PLAN_2026-09-21_01a0c506.md) | Session plan record (agent 01a0c506): wave-4 hardening batch planning. |
| [audits/PR32_TRIAGE_2026-09-21.md](audits/PR32_TRIAGE_2026-09-21.md) | Forensic per-file triage of PR#32 vs merged PR#34 (15 SUPERSEDED / 4 DROP / 3 PORT / 4 ADAPT) — basis of the supersession. |
| [audits/P0_STABILIZATION_2026-09-24.md](audits/P0_STABILIZATION_2026-09-24.md) | Owner-directed P0 day (task-165/166/167): legacy `/creative/*` lane disposition, studio surface wiring, verifiable backups — repro/evidence-first report. |
| [audits/VERIFICATION_GAP_REPORT_2026-09-24.md](audits/VERIFICATION_GAP_REPORT_2026-09-24.md) | Task-180 verification closure (Agent D): GAP-A/B/C closed with executable proof (slideshow/story/pdf artifact verifiers), GAP-D recorded as formal gap, attacks A–H + 3 reverted mutations. |
| [audits/CROSS_PR_TRUTH_2026-09-24.md](audits/CROSS_PR_TRUTH_2026-09-24.md) | Cross-PR truth gate: #67/#68/#70/#71 layer matrix with the branch ≠ PR ≠ merged ≠ CI-on-main distinction, measured with git/gh. |
| [audits/VERIFICATION_TRUTH_MATRIX.json](audits/VERIFICATION_TRUTH_MATRIX.json) | Machine-readable OPERATION→COMMAND→CAPABILITY→JOB→RUNTIME→ARTIFACT→VERIFIER→COMPLETED matrix (PASS/MISSING/BLOCKED/NOT_APPLICABLE, evidence-named per cell). |
| [audits/GATE5_CLOSURE_2026-09-24.md](audits/GATE5_CLOSURE_2026-09-24.md) | Task-181 Gate 5 closure/reconciliation (Agent E): claim-audit truth matrix (prior Gate-5-local claims vs GitHub), PR#71/#74 reconciliation, four reproduced defects (typed failure → COMPLETED, one-state failures, publication leak, trace job_id=null), fixes with regression + 6/6 mutation probes. |
| [audits/GATE5_TRUTH_MATRIX.json](audits/GATE5_TRUTH_MATRIX.json) | Machine-readable Gate 5 claim→evidence matrix + acceptance-gate answers (CLOSED only with Git + CI evidence). |
| [audits/DEAD_ENGINES_2026-09-22.md](audits/DEAD_ENGINES_2026-09-22.md) | Dead-engine verification (zero importers, measured gates), five-option wiring analysis, negative controls, and the recorded residuals. |
| [audits/CAPTION_PRODUCTION_LANE_2026-09-26.md](audits/CAPTION_PRODUCTION_LANE_2026-09-26.md) | Caption Pack production audit: operation truth matrix, golden engineering invariants, timing/RTL/engine decisions, and evidence limits. |
| [audits/CONTINUUM_CLOSURE_2026-09-27.md](audits/CONTINUUM_CLOSURE_2026-09-27.md) | Continuum evidence-foundation closure (task-184 / task-154): 95%-per-pack coverage gate, fail-closed snapshot, replayable mutation campaign, exact-SHA CI — with the recorded lost-lineage recovery. |
| [audits/MASTER_ARCHITECTURAL_ASSESSMENT_2026-09-27.md](audits/MASTER_ARCHITECTURAL_ASSESSMENT_2026-09-27.md) | Exact-SHA Phase Zero assessment: actual runtime, trust boundaries, Continuum/GitHub truth, five-angle research decisions, gaps, and risk register. |
| [audits/EXECUTION_PLAN_2026-09-27.md](audits/EXECUTION_PLAN_2026-09-27.md) | Phased implementation plan with dependencies, verification/CI strategy, operational gates, and Definition of Done. |
| [audits/FORENSIC_MAINLINE_RECOVERY_2026-10-06.md](audits/FORENSIC_MAINLINE_RECOVERY_2026-10-06.md) | Exact-SHA mainline truth audit: release-metadata defects (README version, lockstep guard, Continuum snapshot) with the delivered fixes and honest production limitations. |
| [audits/2026-09-28-master-forensic-evolution.md](audits/2026-09-28-master-forensic-evolution.md) | Storage/R2 forensic evolution report: live truth, governance, four unified-cloud fixes, two R2 fail-closed fixes, mutation evidence, and residual handoffs. |
| [audits/NEXUS_STABILIZATION_HANDOFF_2026-10-09.md](audits/NEXUS_STABILIZATION_HANDOFF_2026-10-09.md) | Dated Phase-1 stabilization handoff: live PR inventory, exact-SHA remediation evidence, Board fence correction, CI blockers, and backup/restore limits. |

| [audits/M17_PRINCIPAL_ENGINEER_REPORT_2026-11-01.md](audits/M17_PRINCIPAL_ENGINEER_REPORT_2026-11-01.md) | M17 forensic baseline before the P0 correction: PR #300 was already merged, the tasks are canonical on `main`, `.circleci/` never existed in any commit, CircleCI was never a required check, and the creative surface deleted an admitted job's input before enqueue — with three real-queue reproductions. |
| [audits/NEXUS_MASTER_FORENSIC_REPAIR_REPORT_2026-11-03.md](audits/NEXUS_MASTER_FORENSIC_REPAIR_REPORT_2026-11-03.md) | Master closure re-validation of the D-0036 redelivery boundary and the IBPC closure: three defects closed as code (workspace-node symlink substitution, unrepaired private-directory mode, a raw i18n key leaked to the user), with exact-SHA evidence, mutation results, and the recorded limitations (LangSmith/Jules connectivity included). |
| [audits/NEXUS_OMNI_MASTER_FORENSIC_AUDIT_2026-11-03.md](audits/NEXUS_OMNI_MASTER_FORENSIC_AUDIT_2026-11-03.md) | NEXUS-OMNI master forensic audit: Phase-Zero ground truth, repository archaeology, first-party inventory, architecture assessment, findings ledger, and the sixteen mission answers. |
| [audits/NEXUS_OMNI_SECURITY_PRIVACY_AUDIT_2026-11-03.md](audits/NEXUS_OMNI_SECURITY_PRIVACY_AUDIT_2026-11-03.md) | NEXUS-OMNI security & privacy audit: STRIDE/OWASP threat model, bandit review, SSRF/shell/crypto, AI-security (Intent≠Authority), the three privacy modes, privacy data-flow map and retention matrix. |
| [audits/NEXUS_OMNI_CI_CD_SUPPLY_CHAIN_AUDIT_2026-11-03.md](audits/NEXUS_OMNI_CI_CD_SUPPLY_CHAIN_AUDIT_2026-11-03.md) | NEXUS-OMNI CI/CD & supply-chain audit: the `queue-ownership-mutations` disk-exhaustion root cause and fix, workflow-security review, required-vs-advisory checks, runner disk budget. |
| [audits/NEXUS_OMNI_DEPENDENCY_GATE_2026-11-05.md](audits/NEXUS_OMNI_DEPENDENCY_GATE_2026-11-05.md) | Dependency-vulnerability gate: `scripts/dependency_audit.py` + reviewed allow-list make `pip-audit` an enforced, self-expiring gate; corrects the earlier `filelock` "bump to 4.2.1" recommendation (blocked by the `litellm` `filelock<4.0` cap). |
| [audits/NEXUS_OMNI_AUDIT_RESPONSE_2026-11-05.md](audits/NEXUS_OMNI_AUDIT_RESPONSE_2026-11-05.md) | Response to the independent audit of #316/#317/#318: the two P0 board findings (forgeable PR-merge evidence; `completed_released` satisfying prerequisites), the dependency-gate P1 hardening (real `no-fix` expiry, `(package, id)` keying, merge-blocking, stronger anti-vacuity), and the evidence-hygiene fixes — each with its fix and test. |
| [audits/NEXUS_OMNI_MORNING_HANDOFF_2026-11-05.md](audits/NEXUS_OMNI_MORNING_HANDOFF_2026-11-05.md) | Morning handoff: PR #318 dependency gate delivered (CI green incl. the fail-closed proof), live `main` healthy, #316/#317 re-verified as *unmerged* via git+API, corrections to prior records, and the Now/Next/Later plan. |
| [audits/NEXUS_OMNI_PR_CONVERGENCE_LEDGER_2026-11-03.md](audits/NEXUS_OMNI_PR_CONVERGENCE_LEDGER_2026-11-03.md) | NEXUS-OMNI PR convergence ledger: all 43 open PRs classified A–G with shared-file overlap, an integration matrix, and a dependency-safe merge order. |
| [audits/NEXUS_OMNI_NAGAR_ONE_HANDOFF_2026-11-06.md](audits/NEXUS_OMNI_NAGAR_ONE_HANDOFF_2026-11-06.md) | NAGAR-ONE campaign handoff: PRs #319/#320/#321 (all required checks green), the two real CI defects found and fixed (migration-head coupling; PostgreSQL golden embeds the head), the honest DEFERRED status of durable IBPC, and the Now/Next/Later plan. |
| [audits/NAGAR_F1_LIVE_TRUTH_2026-11-08.md](audits/NAGAR_F1_LIVE_TRUTH_2026-11-08.md) | Live-truth audit of the task-282 Slice-2 F1 ownership fence: corrects a false board merge-claim (the fence is not on `main`), documents the live-on-main orphan-binding defect, and closes the durable mutation-harness shadowed-import hole. |
| [audits/NEXUS_NAGAR_MACRO_AUDIT_2026-11-08.md](audits/NEXUS_NAGAR_MACRO_AUDIT_2026-11-08.md) | Macro-architecture audit + roadmap: what NEXUS/NAGAR is, its enforced boundaries and evidence culture, six ordered risks (board truth, PR-convergence debt, schema-2 lane divergence, deferred wiring), and a Now/Next/Later roadmap. |
| [audits/NAGAR_F1_CLOSEOUT_2026-11-08_FA.md](audits/NAGAR_F1_CLOSEOUT_2026-11-08_FA.md) | F1 campaign closeout (Persian): live truth, findings/actions (false board merge-claim corrected; live-on-main orphan-binding defect; harness guard), evidence, and the honest residual list. |
| [audits/NEXUS_OMNI_RUNTIME_DATA_RECOVERY_AUDIT_2026-11-03.md](audits/NEXUS_OMNI_RUNTIME_DATA_RECOVERY_AUDIT_2026-11-03.md) | NEXUS-OMNI runtime/data/recovery audit: queue ownership/fencing/passport, effect outbox, DB and migrations, asset library, and the backup/restore findings (housekeeping red). |
| [audits/NEXUS_OMNI_MORNING_HANDOFF_2026-11-03.md](audits/NEXUS_OMNI_MORNING_HANDOFF_2026-11-03.md) | NEXUS-OMNI morning handoff: executive summary, delivered fixes (PR #304/#305), open risks with owners, what is NOT proven, and the Now/Next/Later plan. |
| [audits/NEXUS_OMNI_LIVE_CLOSEOUT_2026-11-04_FA.md](audits/NEXUS_OMNI_LIVE_CLOSEOUT_2026-11-04_FA.md) | NEXUS-OMNI live closeout (Persian): post-merge ground truth on `main` @ `b63a22a8`, the seven merged PRs, the Manus-artifact absence record, precise CI state, B2/R2 changes, backup/restore truth, SEC-4 status, the 42-PR classification, board-drift reconciliation, and the owned remediation plan. |
| [audits/NEXUS_OMNI_DELTA_2026-11-05.md](audits/NEXUS_OMNI_DELTA_2026-11-05.md) | NEXUS-OMNI 2026-11-05 delta: live-main re-verification (PR #315 merged, mutation job green), the board-prerequisite enforcement finding + fix (PR #316), the fail-closed `maintenance` backup analysis, supply-chain re-check, and the honest Now/Next/Later. |
| [audits/NEXUS_OMNI_FINAL_PREMERGE_PROOF_2026-11-06.md](audits/NEXUS_OMNI_FINAL_PREMERGE_PROOF_2026-11-06.md) | Final pre-merge hardening & integration proof for #316/#317/#318: the two P0 board findings (forgeable PR-merge evidence; `completed_released` satisfying prerequisites) and the dependency-gate P1 hardening, each with its fix, test and killed mutation — plus the combined-tree integration proof (zero conflicts, all gates green) and the explicit proven / NOT_PROVEN boundary. |
| [audits/NAGAR_ONE_P0_FINAL_CLOSEOUT_2026-11-07.md](audits/NAGAR_ONE_P0_FINAL_CLOSEOUT_2026-11-07.md) | NAGAR-ONE P0 final closeout & PR reconciliation: the merge train #320→#321→#319→#322 (live `main` `5ed6d4e1`), the P0 confirmation-boundary fence (`6420432b`, 25/25 mutants), the R1..R29 boundary-law register reconciliation, the #294 OpenGrep false-positive disposition, and the honest residuals (D-0038). |
| [audits/NEXUS_OMNI_FORENSIC_CLOSURE_2026-11-11.md](audits/NEXUS_OMNI_FORENSIC_CLOSURE_2026-11-11.md) | NEXUS-OMNI forensic closure: the proven PR #330 OPERATION_TRUTH drift root cause and its green fix (24/24 CI), the new local pre-push truth gate + parity guard (PR #331, 24/24 CI), the honest `NOT_WIRED` IBPC triad status, the security/single-authority audit, and the CI gotchas (cancelled superseded runs; the always-failing non-required CircleCI check). |

## Engineering (mission records)

| Document | What it is |
|---|---|
| [engineering/SCRIPT_DISPOSITION_REGISTRY.md](engineering/SCRIPT_DISPOSITION_REGISTRY.md) | Who runs each evidence-producing script, what it proves, and the failure mode if it silently stops running — with the anchor/isolation contract every mutation campaign must satisfy. |
| [W3-A production reachability ratchet](../tests/architecture/test_w3a_production_reachability_ratchet.py) | AST-only gate tracking reachable production modules, production roots, and reviewed orphan ceilings. |
| [engineering/NAGAR_LIVE_EDITING_LIVE_AUDIT.md](engineering/NAGAR_LIVE_EDITING_LIVE_AUDIT.md) | M0 live audit for mission NAGAR-IBPC-LIVE-EDITING-01: 21-component inventory with file evidence, real execution path, verifier calibration, forbidden paths, NOW/NEXT/LATER. |
| [engineering/NAGAR_IBPC.md](engineering/NAGAR_IBPC.md) | The IBPC slice (intent-bound proof capsules for live editing): chain, red-line→test map, scope semantics, verifier calibration, fencing, privacy, package map — plus the security closure (threat model, audio-ingress policy, approval identity contract, 13/13 mutation evidence) and the honest in-process lifecycle table (Implemented…ProductionVerified labels). |
| [engineering/SCRIPT_DISPOSITION_REGISTRY.md](engineering/SCRIPT_DISPOSITION_REGISTRY.md) | Disposition of all 71 files in `scripts/`: category (`CI_GATE`, `MUTATION_HARNESS`, `BENCHMARK_HARNESS`, `OPERATOR_UTILITY`, `RELEASE_TOOL`), the CI job that invokes it (derived from the workflows, not from memory), the exact command, and the 42 scripts no workflow runs — with the gap that matters called out. |
| [engineering/NAGAR_ONE_TRUTH_MATRIX.md](engineering/NAGAR_ONE_TRUTH_MATRIX.md) | The NAGAR-ONE technical truth matrix: every core capability labelled VERIFIED/PARTIAL/MISSING/BLOCKED/DEFERRED with its implementation site, test/evidence, and remaining gap — and the Stage 0–3 gate status. |
| [engineering/W11X_PREMISE_AUDIT.md](engineering/W11X_PREMISE_AUDIT.md) | Dated audit of the W11X mission brief against the live tree: which premises were false (PR counts, SHAs, module paths, a table that never existed), the measured 16-PR / ~100k-line harvest surface, a capability-presence table for CP-2…CP-8, and the one checkpoint (CP-1) this branch actually delivers with its non-vacuous tests. |
| [engineering/W11X_PHASE2_PR_FORENSIC_TRIAGE.md](engineering/W11X_PHASE2_PR_FORENSIC_TRIAGE.md) | Forensic triage of all 45 open pull requests measured from git: per-PR head/merge-base/added-lines, byte identity of every touched `src/` path against main, a five-way verdict (superseded / partial / harvested / unique-pending / test-only), the `#247` perception-pack harvest with its 80 passing PR tests, and an explicit list of what was *not* harvested and why. |
| [evidence/p0/ci_parity_addendum.json](evidence/p0/ci_parity_addendum.json) | Machine output of the closeout's gates at `f574e48`: the 20-chunk parity run with per-chunk exit codes and counts, the 11 842 = 11 842 collection proof, ruff/mypy/deptry/pack-coverage/truth-doctor results, the three blocking `soupsieve` advisories with the proof that no published version fixes them, and the SHA-256 of every artifact it cites. |
| [evidence/p0/evidence.json](evidence/p0/evidence.json) | The P0 durability bundle, generated by `scripts/p0_evidence.py` on a live PostgreSQL 16.2: migrate, persistence, dump→verify→restore DR proof, backend policy, truth gate and a 20 000-row restore benchmark — `all_checks_passed: true`. |

## History (archived — read-only, never a source of truth)

| Document | What it is |
|---|---|
| [history/architecture-v2.0.0.md](history/architecture-v2.0.0.md) | The v2.0.0 architecture diagram, archived with a banner when the suite replaced it. |
| [history/PHASE_D_ARCHITECTURE.md](history/PHASE_D_ARCHITECTURE.md) | Phase D (schema management) engineering record; superseded by DECISION_LOG. |
| [history/v2-roadmap-strategy.md](history/v2-roadmap-strategy.md) | Pre-v2 growth strategy (June 2025); delivered items landed, rest superseded by the seven-phase roadmap. |
| [history/todo-v1.2.0.md](history/todo-v1.2.0.md) | Session checklist, v1.2.0 era. |
| [history/todo-v1.3.0.md](history/todo-v1.3.0.md) | Session checklist, v1.3.0 era. |
| [history/todo-v2.0.0.md](history/todo-v2.0.0.md) | Session checklist, v2.0.0 era. |
| [history/todo-v2.1.0.md](history/todo-v2.1.0.md) | Session checklist, v2.1.0 era. |
| [history/todo-step3-pending.md](history/todo-step3-pending.md) | Unfinished items from the v1.x step-3 plan. |

---

## Rules of this map

1. **One index.** A new document is added to the right table above in the same PR that adds the file.
2. **Living vs dated.** `architecture/` is updated in place; `audits/` and `history/` are dated and immutable.
3. **Every structural claim has an enforcer.** If a page states a boundary or invariant, it names the test that guards it ([`MODULE_MAP.md`](architecture/MODULE_MAP.md) §3 is the register).
4. **Numbers are reproducible.** Documents that quote counts (files, operations, tests) include the command that regenerates them ([`TESTING.md`](architecture/TESTING.md) §6).
5. **Language.** English is canonical for architecture, CI, and PR text; Persian summaries exist for the owner and defer to the English text. The board and AGENTS.md remain bilingual by design.
6. **Enforcement.** `pytest -q tests/unit/test_docs_integrity.py` — run it before pushing a documentation change.
