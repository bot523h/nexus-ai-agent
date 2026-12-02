# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `HEAD` SHA: `e7f8dd0de8cfde96ce453bf93355a03e9495eb7a`
- Worktree dirty: `False`
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-02T15:25:40+00:00` on CPython `3.11.2`

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 28.878 | 31.464 | 1.578 | 28.603 | 31.464 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.576 | 0.701 | 0.078 | 0.556 | 0.701 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.620 | 1.669 | 0.062 | 1.547 | 1.669 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 131.977 | 148.540 | 9.786 | 131.229 | 148.540 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 7.553 | 7.776 | 0.131 | 7.545 | 7.776 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 2.283 | 2.976 | 0.439 | 2.163 | 2.976 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 31.464, trial_2: 28.603, trial_3: 28.878
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.576, trial_2: 0.556, trial_3: 0.701
- `universal_surface_contracts_94_ops` — trial_1: 1.669, trial_2: 1.620, trial_3: 1.547
- `l4_certification_orchestrator_wal_e2e` — trial_1: 131.229, trial_2: 131.977, trial_3: 148.540
- `allen_interval_algebra_16node_closure` — trial_1: 7.553, trial_2: 7.545, trial_3: 7.776
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 2.283, trial_2: 2.163, trial_3: 2.976

**Overall: PASS**
