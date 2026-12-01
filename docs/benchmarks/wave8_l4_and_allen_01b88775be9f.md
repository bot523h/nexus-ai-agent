# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `HEAD` SHA: `01b88775be9f2a3ad97ddb5e24e185d3736b33f5`
- Worktree dirty: `False`
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-01T04:51:27+00:00` on CPython `3.11.2`

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 4.898 | 550.829 | 315.703 | 3.138 | 550.829 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.935 | 1.077 | 0.205 | 0.672 | 1.077 |
| W3 | `universal_surface_contracts_91_ops` | 3 | 4332.017 | 4910.793 | 349.849 | 4280.894 | 4910.793 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 4369.243 | 4492.773 | 74.058 | 4360.233 | 4492.773 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 22.670 | 30.891 | 9.603 | 11.748 | 30.891 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 2.943 | 5.252 | 1.335 | 2.936 | 5.252 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 550.829, trial_2: 3.138, trial_3: 4.898
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.935, trial_2: 0.672, trial_3: 1.077
- `universal_surface_contracts_91_ops` — trial_1: 4910.793, trial_2: 4332.017, trial_3: 4280.894
- `l4_certification_orchestrator_wal_e2e` — trial_1: 4360.233, trial_2: 4492.773, trial_3: 4369.243
- `allen_interval_algebra_16node_closure` — trial_1: 30.891, trial_2: 11.748, trial_3: 22.670
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 2.936, trial_2: 2.943, trial_3: 5.252

**Overall: PASS**
