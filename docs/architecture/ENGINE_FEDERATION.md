# Engine Federation (NEF)

`creative/federation/` is the **Nagar Engine Federation**: a contract layer, a
deterministic DAG compiler, real-compute adapters for the eight flagship engines
plus the seven operational packs, an independent three-tier master verifier, and
two golden pipelines that end in a sealed `VERIFIED_ARTIFACT` passport.

The package is a *producer of evidence*, not a second write path: it never edits a
project revision, it reads authorized inputs, writes staged artifacts, and seals a
passport. Promotion to `VERIFIED_ARTIFACT` is possible from exactly one symbol
(`IndependentMasterVerifier.promote_to_verified_artifact`); an engine adapter that
tries to emit that output class fails at construction time.

## 1. Layers

```mermaid
flowchart TD
    IR["Typed Creative IR<br/>dag_compiler"] --> DAG["CompiledFederationDAG<br/>Kahn, lexicographic, fenced"]
    REG["NagarEngineFederationRegistry<br/>+ GUM portfolio optimizer"] --> DAG
    DAG --> RUN["Adapters (real compute)<br/>AETHEL · TITAN · ATLAS · MORPHEUS<br/>CHRONOS · OMEGA · VERITAS · PROMETHEUS<br/>+ EDIT CAPTION DELIVERY MOTION SCENE PORTRAIT SLIDESHOW"]
    RUN --> VER["IndependentMasterVerifier<br/>Tier 1 integrity · Tier 2 semantic · Tier 3 physical"]
    VER --> SEAL["VerifiedArtifactBundle<br/>FederationArtifactPassport"]
    LEDGER[("SQLite WAL ledger<br/>jobs · attempts · telemetry · passports")] --- RUN
    LEDGER --- SEAL
```

| Module | Responsibility |
|---|---|
| `contracts.py` | frozen enums, `RationalMediaTimebase` (exact `Fraction` media time), colorimetric/coordinate contracts with a Gramian condition number, deterministic execution keys, `EngineManifest`/request/result, the `VERIFIED_ARTIFACT` construction lock |
| `registry_and_portfolio.py` | self-aware engine registry, ABI/duplicate registration rules, hardware preflight, constrained multi-objective portfolio selection with a GUM lower-confidence quality bound and fail-closed abstention on an empty feasible set |
| `dag_compiler.py` | lexicographic Kahn topological sort, cycle extraction, timebase/colorimetric edge laws, per-node engine resolution, wavefront memory budgeting, deterministic DAG digest + per-node fencing epoch |
| `adapters.py` | deterministic math and real file output: 180°/30° camera laws, Beer–Lambert/Coppens/Henyey–Greenstein optics, CoC, Procrustes + bone-length identity, CIEDE2000 continuity, ITU-R BS.1770-4 gated loudness with 4x true peak, GUM physics court, RFC 6962 Merkle governance, seven operational packs |
| `master_verifier.py` | three independent tiers, five-state verdict synthesis, passport signing through `StaticKeyRing`, fail-closed refusal to promote anything that is not `PASS` |
| `golden_pipelines.py` | `NAGAR-GOLDEN-MEDIA-PIPELINE-V1` and `NAGAR-CINEMATIC-PRODUCTION-V2` end to end on real PNG/WAV files, with approval-token binding and a durable WAL ledger |
| `self_check.py` | the reachable surface: one call that runs a golden slice in a temporary workspace and reports per-stage evidence |

## 2. Reachability

A capability that cannot be reached from outside the package does not exist. The
federation is reachable three ways, each with a test that would fail if the wiring
were removed:

| Surface | Entry point | Proving test |
|---|---|---|
| CLI | `python -m nexus_ai_agent.nagar --federation` → `_verify_federation()` prints one `FEDERATION:` evidence line per stage and exits non-zero unless the passport seals | `tests/unit/test_nagar_federation_surface.py::test_cli_federation_flag_prints_stage_evidence` |
| Studio API | `POST /api/studio/v2/federation/execute-golden-pipeline` (`api/studio_federation.py`, mounted by `studio_web.py`) | `tests/unit/test_nagar_federation_surface.py::test_studio_router_projects_the_golden_pipeline` |
| Python | `creative.federation.self_check.run_federation_self_check` | `tests/unit/creative/federation/test_edge_cases.py::test_self_check_uses_an_explicit_workspace_root` |

The API router is a separate module on purpose: `studio_web` must not import
`creative`, so the projection lives in `api/studio_federation.py` and returns the
report's JCS dictionary (digests and verdicts), never a filesystem path.

## 3. Laws

| Id | Law | Enforcing test |
|---|---|---|
| R32 | Only the verifier may construct `EngineOutputClass.VERIFIED_ARTIFACT`; a `PASS` verdict is required before sealing, and a sealed passport must re-verify against the keyring | `tests/unit/creative/federation/test_contracts_and_portfolio.py`, `tests/unit/creative/federation/test_master_verifier_and_ledger.py::test_tier_two_proves_semantic_postconditions`, `tests/unit/creative/federation/test_edge_cases.py::test_golden_pipeline_refuses_a_passport_that_does_not_verify` |
| R33 | Compilation is deterministic and fail-closed: identical IR yields an identical DAG digest, a cycle names its nodes, and an unresolvable or vanishing engine is a hard error | `tests/unit/creative/federation/test_dag_compiler_and_adapters.py`, `tests/unit/creative/federation/test_edge_cases.py::test_dag_compilation_fails_closed_when_an_engine_vanishes` |
| R34 | A pack that needs a kernel which was not injected reports `BLOCKED`; it never reports ready | `tests/integration/test_nef_golden_pipelines_e2e.py`, `tests/architecture/test_nef_federation_conformance.py` |
| R35 | Durable execution state lives in one SQLite WAL ledger: a stale fencing epoch, a cancelled job, or a cancelled attempt cannot commit | `tests/unit/creative/federation/test_master_verifier_and_ledger.py`, `tests/integration/test_nef_golden_pipelines_e2e.py` |

## 4. Evidence commands

```bash
python -m nexus_ai_agent.nagar --federation        # reachable surface, exit 0 = sealed
pytest -o addopts="" --cov=src/nexus_ai_agent/creative/federation --cov-branch \
    tests/unit/creative/federation tests/integration/test_nef_golden_pipelines_e2e.py
python scripts/run_nef_federation_mutations.py     # 60 targeted mutants, all must be killed
python scripts/benchmark_nef_federation.py         # N=3, six workloads, bound to HEAD
```

The coverage gate is 100.0% statements **and** 100.0% branches over the package
(including `self_check.py`); a survivor in the mutation campaign is a red build,
not a warning.
