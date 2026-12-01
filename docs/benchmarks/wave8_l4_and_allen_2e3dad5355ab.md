# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `HEAD` SHA: `2e3dad5355ab80e0045bb340595388d1ff608022`
- Worktree dirty: `False`
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-01T01:39:14+00:00` on CPython `3.11.2`

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 3.039 | 449.522 | 257.810 | 2.923 | 449.522 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.681 | 0.825 | 0.094 | 0.647 | 0.825 |
| W3 | `universal_surface_contracts_91_ops` | 3 | 4117.887 | 4706.145 | 360.109 | 4052.155 | 4706.145 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 4188.169 | 4312.844 | 127.197 | 4058.466 | 4312.844 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 12.227 | 17.758 | 3.383 | 11.619 | 17.758 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 2.912 | 3.440 | 0.320 | 2.861 | 3.440 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 449.522, trial_2: 2.923, trial_3: 3.039
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.825, trial_2: 0.647, trial_3: 0.681
- `universal_surface_contracts_91_ops` — trial_1: 4706.145, trial_2: 4117.887, trial_3: 4052.155
- `l4_certification_orchestrator_wal_e2e` — trial_1: 4058.466, trial_2: 4188.169, trial_3: 4312.844
- `allen_interval_algebra_16node_closure` — trial_1: 17.758, trial_2: 11.619, trial_3: 12.227
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 2.861, trial_2: 3.440, trial_3: 2.912

**Overall: PASS**
