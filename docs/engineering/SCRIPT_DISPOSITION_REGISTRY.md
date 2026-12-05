# Script Disposition Registry

Every script under `scripts/` that exists to *produce evidence* must say who runs
it, what it proves, and what happens if it silently stops running. A script that
is documented as evidence but never executed by a pipeline is the failure mode
this registry exists to prevent: the claim survives, the proof does not.

Two dispositions are recognised:

| Disposition | Meaning |
| --- | --- |
| **CI-executed** | A workflow step runs this script on every pull request. Its status is the evidence. |
| **Operator/local** | The script needs secrets, a GPU, or a human decision. It is not a CI gate; it is run by the operator and its output is committed. |

---

## Stage 5 — Workbench & Memory (v3.13.0)

| Script | Disposition | Workflow / job | What it proves | Failure mode if skipped |
| --- | --- | --- | --- | --- |
| `scripts/run_stage5_workbench_memory_mutations.py` | **CI-executed** | `.github/workflows/ci.yml` → `execution-core-mutations` (detached `mutation-worktree`) | 75 deterministic mutants with **75 unique ids** (40 across `creative/studio_workbench/**`, `W01`–`W40`; 35 across the Stage 5 `memory/**` suite, `M01`–`M38`), each killed by the shipped unit suites. `audit_mutant_ids()` fails closed unless the campaign is 75 probes, 75 distinct ids, 75 distinct anchors, and every id wears the prefix of its own layer; a summary table of all 75 is printed at the end of a run. Ids are stable labels rather than ordinals (`W01`–`W40` is complete; `M01`–`M38` carries three retired gaps, `M10`/`M12`/`M13`, dropped as equivalent mutants), and the table's ordinal column is the authoritative 1..75 enumeration. The P0/P1 audit remediation re-anchored ten mutants whose target text moved (the transfer-matrix abduction, the per-treatment identifiability gate, the cycle-aware lineage consistency flag, the reservation-owned revision parent and the clipped e-factor), so the campaign still reports 75/75 `VALID_KILL` against the current source. Every mutant must be a non-equivalent `VALID_KILL`: pytest exits **1**, the output carries no infrastructure marker, an expected node ID appears on a `FAILED` line, and a real assertion/exception effect is present. | The rational-timeline, colorimetric, Myers-diff, idempotency, d-separation, identification, PSD and anytime-validity guards are documented as attacked but never attacked. |
| `scripts/benchmark_stage5_workbench_memory.py` | **Operator/local** (committed output) | — | `N=3` trials across six Stage 5 workloads (1 000-clip timeline algebra, BT.2020 scopes + CIE 1976 gamut, Myers revision comparator, vertical-slice end-to-end, Pearl SCM + Joseph abduction, 1 000-node lineage reconciler), with the measured commit SHA and a clean-worktree assertion baked into the JSON; the vertical-slice workload renders the timeline's full rational duration (2 s → 48 frames) so the number measures the shipping frame-budget policy rather than a truncated render, and the artifact is re-measured on a clean tree after every change to the workbench. | Performance claims are unbacked: no artifact ties a number to a commit. |

The PR #378 audit re-pointed eight workbench probes at guards that were
previously unproven, and every one of them is now a *mutation* claim rather than
a test claim: the canonical clip fingerprint (`W40` — a moved or trimmed
`clip-01` must change the request digest), the passport HMAC (`W02`), the render
quality gate (`W03`), CAS content addressing (`W19`), RFC 6962 domain separation
(`W28`), the actor authority gate (`W37`), the revision parent chain (`W36`) and
the idempotency comparison itself (`W34`). The Stage 5 coverage floor that
accompanies them is a workflow step, not a script: `.github/workflows/ci.yml` →
`test` → *Stage 5 workbench + memory coverage floor (99% line+branch)*.

### Harness isolation contract

Both Stage 5 scripts honour the same three rules as the other campaigns, and
`tests/unit/test_stage5_mutation_harness_anchors.py` fails the build if any of
them drifts:

1. **Ids are unique and anchors occur exactly once**, and every mutant still
   parses (`ast.parse`). A duplicated id hides one probe behind another; a
   duplicated anchor silently mutates only the first occurrence.
2. **`PYTHONPATH` is pinned to the tree under mutation.** CI runs the campaign in
   a detached worktree while the package is installed editable; without the pin
   the mutants are written to one tree and imported from another, producing a
   perfect-looking 0/75.
3. **Restore is byte-exact.** Three-layer `.pyc` purge (single cache file,
   `__pycache__` glob, `invalidate_caches`) plus a `finally:` block and a SHA-256
   comparison before and after; a mismatch aborts with exit 4 and the pipeline's
   `git diff --exit-code` step is the second witness.

Execution-core job budget: the job's `timeout-minutes` stays at 30, and
`tests/unit/test_mutation_harness_anchors.py` pins that bound.

---

# Repository registry (main)

All 71 files in `scripts/` with their category and the exact command that runs them.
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

## MUTATION_HARNESS (38)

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
| `run_remediation_guard_mutations.py` | `remediation-guard-mutations` | `python scripts/run_remediation_guard_mutations.py` |
| `run_unified_cloud_honesty_mutations.py` | — (manual) | `python scripts/run_unified_cloud_honesty_mutations.py` |
| `run_w0_w3_l4_closure_mutations.py` | `execution-core-mutations` | `python scripts/run_w0_w3_l4_closure_mutations.py` (`--only M07`, `--list`) |
| `run_wave4_studio_e2e_mutations.py` | — (manual) | `python scripts/run_wave4_studio_e2e_mutations.py` |
| `run_wave7_dr_and_catalog_mutations.py` | `wave7-dr-catalog-mutations` | `python scripts/run_wave7_dr_and_catalog_mutations.py` (`--only M01`, `--list`) |
| `run_wave8_l4_and_allen_mutations.py` | `execution-core-mutations` | `python scripts/run_wave8_l4_and_allen_mutations.py` (`--only M01`, `--list`, `--subprocess`) |
| `run_wave9_real_media_slice_mutations.py` | `wave9-real-media-mutations` | `python scripts/run_wave9_real_media_slice_mutations.py` (`--only M01`, `--timeout 300`) |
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

## BENCHMARK_HARNESS (11)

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
| `benchmark_wave7_dr_and_catalog.py` | — (manual) | `python scripts/benchmark_wave7_dr_and_catalog.py --require-clean` |
| `benchmark_wave8_l4_and_allen.py` | — (manual) | `python scripts/benchmark_wave8_l4_and_allen.py --require-clean` |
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

41 scripts run only on demand. That is a deliberate disposition for operator utilities and
for benchmarks (their artifacts are committed under `docs/audits/benchmarks/` and `docs/benchmarks/`), and a *gap* for a
mutation harness whose kill count is quoted as evidence: the plain test suite then guards that code,
not the campaign. Wiring one is a two-line change in `.github/workflows/ci.yml` — the
`execution-core-mutations` job shows the pattern (isolated worktree, `PYTHONDONTWRITEBYTECODE=1`,
then the tree-must-be-unchanged check).

**CI_GATE** — `ci_parity.py`, `deploy_smoke.py`, `smoke_e2e.py`

**MUTATION_HARNESS** — `asset_library_mutation_check.py`, `asset_library_mutations.py`, `execution_trace_mutations.py`, `llm_queue_mutations.py`, `mutate_omega_audio.py`, `retention_verdict_mutations.py`, `run_audio_engine_mutations.py`, `run_causal_graph_mutations.py`, `run_wave4_studio_e2e_mutations.py`, `run_wave9_real_media_slice_mutations.py`, `runtime_service_grant_guard_mutations.py`, `shell_sandbox_mutations.py`, `task255_mutation_probes.py`, `w10x_scientific_mutations.py`, `w5_mutations.py`, `w6_mutations.py`

**BENCHMARK_HARNESS** — `bench_caption.py`, `bench_render.py`, `benchmark_causal_graph_analysis.py`, `benchmark_nef_federation.py`, `benchmark_w0_w3_l4_closure.py`, `benchmark_wave4_studio_e2e.py`, `benchmark_wave6_playground_marketplace.py`, `benchmark_wave7_dr_and_catalog.py`, `benchmark_wave8_l4_and_allen.py`, `benchmark_wave9_real_media_slice.py`, `omega_stage_a_benchmarks.py`, `p0_benchmark.py`, `w5_benchmark.py`

**OPERATOR_UTILITY** — `agent_board.py`, `bootstrap_dev.sh`, `bootstrap_env.py`, `certify_l4_operations.py`, `cognition_quality_eval.py`, `dr_proof.py`, `merge_agent_board.py`, `p0_evidence.py`, `p0_type_fidelity.py`, `pr_convergence.py`, `termux_install.sh`, `verify_f002_regression.sh`