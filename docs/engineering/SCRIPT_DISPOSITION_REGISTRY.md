# Script disposition registry

All 69 files in `scripts/` with their category and the exact command that runs them.
A category is a *contract*, not a label: `MUTATION_HARNESS` means the harness restores every mutated
file and re-verifies its SHA-256, and `CI_GATE` means the named workflow step fails the build.

The CI column is derived from `.github/workflows/*.yml` (the `run:` string that names the file), not
from memory. Regenerate the two halves with:

```bash
ls scripts/*.py scripts/*.sh | wc -l          # inventory
grep -rn "scripts/" .github/workflows/       # who invokes what
```

Categories: `CI_GATE`, `MUTATION_HARNESS`, `BENCHMARK_HARNESS`, `OPERATOR_UTILITY`, `RELEASE_TOOL`.

## CI_GATE (11)

Blocks a merge or a release. Deterministic and network-free where possible; the named workflow step fails the build.

| Script | CI job | Invocation |
|---|---|---|
| `check_board_integrity.py` | `lint`, `lint-fast` | `python scripts/check_board_integrity.py` |
| `ci_install.sh` | every job (17 invocations, 4 workflows) | `bash scripts/ci_install.sh ".[dev]"` |
| `ci_parity.py` | — (manual) | `python scripts/ci_parity.py` |
| `continuum_gate.py` | `continuum-evidence` | `python scripts/continuum_gate.py --out ci-artifacts/continuum-gate.json` |
| `dependency_audit.py` | `dependency-audit`, `test` | `python scripts/dependency_audit.py` |
| `deploy_smoke.py` | — (manual) | `python scripts/deploy_smoke.py` |
| `extras_matrix.py` | `extras-matrix`, `lint-fast` | `python scripts/extras_matrix.py check` |
| `langsmith_smoke.py` | `smoke` | `python scripts/langsmith_smoke.py` |
| `merge_base_guard.py` | `merge-base-guard` | `python scripts/merge_base_guard.py check-event` |
| `pack_coverage.py` | `continuum-evidence` | `python scripts/pack_coverage.py --json-out ci-artifacts/pack-coverage.json` |
| `smoke_e2e.py` | — (manual) | `python scripts/smoke_e2e.py` |

## MUTATION_HARNESS (34)

Proves a guard is load-bearing: mutates source bytes, requires the named oracle to go GREEN → RED, restores every file and re-verifies its SHA-256.

| Script | CI job | Invocation |
|---|---|---|
| `api_gate_mutations.py` | `api-gate-mutations` | `python scripts/api_gate_mutations.py` |
| `asset_library_mutation_check.py` | — (manual) | `python scripts/asset_library_mutation_check.py` |
| `asset_library_mutations.py` | — (manual) | `python scripts/asset_library_mutations.py` |
| `b2_blob_tier_mutations.py` | `b2-blob-tier-mutations` | `python scripts/b2_blob_tier_mutations.py` |
| `board_referee_mutations.py` | `governance-mutations` | `python scripts/board_referee_mutations.py` |
| `ci_torch_mutations.py` | `trust-mutations` | `python scripts/ci_torch_mutations.py` |
| `continuum_mutations.py` | `continuum-evidence` | `python scripts/continuum_mutations.py --out ci-artifacts/continuum-mutations.json` |
| `creative_redelivery_mutations.py` | `trust-mutations` | `python scripts/creative_redelivery_mutations.py` |
| `durable_project_state_mutations.py` | `trust-mutations` | `python scripts/durable_project_state_mutations.py` |
| `execution_core_mutations.py` | `execution-core-mutations` | `python scripts/execution_core_mutations.py` |
| `execution_trace_mutations.py` | — (manual) | `python scripts/execution_trace_mutations.py` |
| `gate5_mutation_probes.py` | `governance-mutations` | `python scripts/gate5_mutation_probes.py` |
| `ibpc_security_mutations.py` | `trust-mutations` | `python scripts/ibpc_security_mutations.py` |
| `llm_queue_mutations.py` | — (manual) | `python scripts/llm_queue_mutations.py` |
| `mutate_omega_audio.py` | — (manual) | `python scripts/mutate_omega_audio.py` |
| `pack_trust_mutations.py` | `trust-mutations` | `python scripts/pack_trust_mutations.py` |
| `queue_ownership_mutations.py` | `queue-ownership-mutations` | `python scripts/queue_ownership_mutations.py` |
| `retention_verdict_mutations.py` | — (manual) | `python scripts/retention_verdict_mutations.py` |
| `run_audio_engine_mutations.py` | — (manual) | `python scripts/run_audio_engine_mutations.py` |
| `run_causal_graph_mutations.py` | — (manual) | `python scripts/run_causal_graph_mutations.py` |
| `run_nef_federation_mutations.py` | `execution-core-mutations` | `python scripts/run_nef_federation_mutations.py` (`--report REPORT.json`) |
| `run_w0_w3_l4_closure_mutations.py` | `execution-core-mutations` | `python scripts/run_w0_w3_l4_closure_mutations.py` (`--only M07`, `--list`) |
| `run_wave4_studio_e2e_mutations.py` | — (manual) | `python scripts/run_wave4_studio_e2e_mutations.py` |
| `run_wave9_real_media_slice_mutations.py` | `execution-core-mutations` | `python scripts/run_wave9_real_media_slice_mutations.py` (`--only M01`, `--timeout 300`) |
| `runtime_service_grant_guard_mutations.py` | — (manual) | `python scripts/runtime_service_grant_guard_mutations.py` |
| `security_mutation_support.py` | — (manual) | shared runner module — imported by the `*_mutations.py` campaigns; not run directly |
| `security_mutations_remote_key.py` | `remote-key-mutations` | `python scripts/security_mutations_remote_key.py` |
| `shell_sandbox_mutations.py` | — (manual) | `python scripts/shell_sandbox_mutations.py` |
| `task255_mutation_probes.py` | — (manual) | `python scripts/task255_mutation_probes.py` |
| `temporal_mutations.py` | `temporal-mutations` | `python scripts/temporal_mutations.py` |
| `w10x_scientific_mutations.py` | — (manual) | `python scripts/w10x_scientific_mutations.py` |
| `w11x_hardening_mutations.py` | `hardening-mutations` | `python scripts/w11x_hardening_mutations.py` |
| `w4_mutations.py` | `trust-mutations` | `python scripts/w4_mutations.py` |
| `w5_mutations.py` | — (manual) | `python scripts/w5_mutations.py` |
| `w6_mutations.py` | — (manual) | `python scripts/w6_mutations.py` |

## BENCHMARK_HARNESS (10)

Measures latency. Reports N=3 medians and spread, never a single sample dressed up as a tail estimate.

| Script | CI job | Invocation |
|---|---|---|
| `bench_caption.py` | — (manual) | `python scripts/bench_caption.py` |
| `bench_render.py` | — (manual) | `python scripts/bench_render.py` |
| `benchmark_causal_graph_analysis.py` | — (manual) | `python scripts/benchmark_causal_graph_analysis.py` |
| `benchmark_nef_federation.py` | — (manual) | `python scripts/benchmark_nef_federation.py` |
| `benchmark_w0_w3_l4_closure.py` | — (manual) | `python scripts/benchmark_w0_w3_l4_closure.py` |
| `benchmark_wave4_studio_e2e.py` | — (manual) | `python scripts/benchmark_wave4_studio_e2e.py` |
| `benchmark_wave6_playground_marketplace.py` | — (manual) | `python scripts/benchmark_wave6_playground_marketplace.py` |
| `benchmark_wave9_real_media_slice.py` | — (manual) | `python scripts/benchmark_wave9_real_media_slice.py --require-clean` |
| `omega_stage_a_benchmarks.py` | — (manual) | `python scripts/omega_stage_a_benchmarks.py` |
| `p0_benchmark.py` | — (manual) | `python scripts/p0_benchmark.py` (needs a live PostgreSQL) |
| `w5_benchmark.py` | — (manual) | `python scripts/w5_benchmark.py` |

## OPERATOR_UTILITY (12)

Run by a human or an agent, not by CI. Never a merge gate.

| Script | CI job | Invocation |
|---|---|---|
| `agent_board.py` | — (manual) | `python scripts/agent_board.py show` (also `next`, `claim`, `release`, `defer`, `check`) |
| `bootstrap_dev.sh` | — (manual) | `bash scripts/bootstrap_dev.sh` |
| `bootstrap_env.py` | — (manual) | `python scripts/bootstrap_env.py` |
| `certify_l4_operations.py` | — (manual) | `python scripts/certify_l4_operations.py` (re-verify: `--check`) |
| `cognition_quality_eval.py` | — (manual) | `python scripts/cognition_quality_eval.py` |
| `dr_proof.py` | — (manual) | `python scripts/dr_proof.py` (needs a live PostgreSQL) |
| `merge_agent_board.py` | — (manual) | `python scripts/merge_agent_board.py` |
| `p0_evidence.py` | — (manual) | `python scripts/p0_evidence.py` |
| `p0_type_fidelity.py` | — (manual) | `python scripts/p0_type_fidelity.py` (needs a live PostgreSQL) |
| `pr_convergence.py` | — (manual) | `python scripts/pr_convergence.py` |
| `termux_install.sh` | — (manual) | `bash scripts/termux_install.sh` |
| `verify_f002_regression.sh` | — (manual) | `bash scripts/verify_f002_regression.sh` |

## RELEASE_TOOL (2)

Release bookkeeping: version lock-step, lineage, tags, changelog.

| Script | CI job | Invocation |
|---|---|---|
| `check_version_lockstep.py` | `lint-fast` | `python scripts/check_version_lockstep.py` |
| `release_lineage.py` | `release-lineage` | `python scripts/release_lineage.py` |

## Not invoked by any workflow

40 scripts run only on demand. That is a deliberate disposition for operator utilities and
for benchmarks (their artifacts are committed under `docs/audits/benchmarks/`), and a *gap* for a
mutation harness whose kill count is quoted as evidence: the plain test suite then guards that code,
not the campaign. Wiring one is a two-line change in `.github/workflows/ci.yml` — the
`execution-core-mutations` job shows the pattern (isolated worktree, `PYTHONDONTWRITEBYTECODE=1`,
then the tree-must-be-unchanged check).

**CI_GATE** — `ci_parity.py`, `deploy_smoke.py`, `smoke_e2e.py`

**MUTATION_HARNESS** — `asset_library_mutation_check.py`, `asset_library_mutations.py`, `execution_trace_mutations.py`, `llm_queue_mutations.py`, `mutate_omega_audio.py`, `retention_verdict_mutations.py`, `run_audio_engine_mutations.py`, `run_causal_graph_mutations.py`, `run_wave4_studio_e2e_mutations.py`, `run_wave9_real_media_slice_mutations.py`, `runtime_service_grant_guard_mutations.py`, `shell_sandbox_mutations.py`, `task255_mutation_probes.py`, `w10x_scientific_mutations.py`, `w5_mutations.py`, `w6_mutations.py`

**BENCHMARK_HARNESS** — `bench_caption.py`, `bench_render.py`, `benchmark_causal_graph_analysis.py`, `benchmark_nef_federation.py`, `benchmark_w0_w3_l4_closure.py`, `benchmark_wave4_studio_e2e.py`, `benchmark_wave6_playground_marketplace.py`, `benchmark_wave9_real_media_slice.py`, `omega_stage_a_benchmarks.py`, `p0_benchmark.py`, `w5_benchmark.py`

**OPERATOR_UTILITY** — `agent_board.py`, `bootstrap_dev.sh`, `bootstrap_env.py`, `certify_l4_operations.py`, `cognition_quality_eval.py`, `dr_proof.py`, `merge_agent_board.py`, `p0_evidence.py`, `p0_type_fidelity.py`, `pr_convergence.py`, `termux_install.sh`, `verify_f002_regression.sh`
