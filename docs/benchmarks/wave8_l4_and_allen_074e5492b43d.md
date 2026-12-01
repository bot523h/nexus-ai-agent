# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `HEAD` SHA: `074e5492b43dd9b677d948869b286de6aac20d42`
- Worktree dirty: `False`
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-01T16:17:16+00:00` on CPython `3.11.2`

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 5.179 | 5.429 | 0.740 | 4.041 | 5.429 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 1.418 | 1.440 | 0.039 | 1.363 | 1.440 |
| W3 | `universal_surface_contracts_91_ops` | 3 | 7134.717 | 7163.204 | 565.724 | 6169.409 | 7163.204 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 6368.489 | 6521.419 | 165.190 | 6191.336 | 6521.419 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 11.638 | 16.793 | 2.987 | 11.601 | 16.793 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 4.272 | 5.457 | 1.164 | 3.128 | 5.457 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 5.429, trial_2: 5.179, trial_3: 4.041
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 1.418, trial_2: 1.363, trial_3: 1.440
- `universal_surface_contracts_91_ops` — trial_1: 7134.717, trial_2: 6169.409, trial_3: 7163.204
- `l4_certification_orchestrator_wal_e2e` — trial_1: 6521.419, trial_2: 6368.489, trial_3: 6191.336
- `allen_interval_algebra_16node_closure` — trial_1: 11.601, trial_2: 16.793, trial_3: 11.638
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 4.272, trial_2: 5.457, trial_3: 3.128

**Overall: PASS**
