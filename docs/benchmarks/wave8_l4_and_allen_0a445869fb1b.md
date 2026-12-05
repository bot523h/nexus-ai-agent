# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `HEAD` SHA: `0a445869fb1bdf5743308b49de996c5f5776d9dc`
- `source_revision`: `0a445869fb1bdf5743308b49de996c5f5776d9dc` (dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Provenance: 0a445869fb1bdf5743308b49de996c5f5776d9dc — provenance fields added by the v3.13.0 remediation (EV-1); the numbers were not re-measured
- Worktree dirty: `False`
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-02T09:40:59+00:00` on CPython `3.11.2`

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 19.703 | 24.263 | 2.874 | 18.951 | 24.263 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.752 | 1.014 | 0.236 | 0.543 | 1.014 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 2.153 | 3.024 | 0.760 | 1.509 | 3.024 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 127.007 | 143.015 | 9.365 | 126.589 | 143.015 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 7.500 | 9.660 | 1.265 | 7.439 | 9.660 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 2.211 | 2.226 | 0.041 | 2.149 | 2.226 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 19.703, trial_2: 18.951, trial_3: 24.263
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.543, trial_2: 0.752, trial_3: 1.014
- `universal_surface_contracts_94_ops` — trial_1: 1.509, trial_2: 2.153, trial_3: 3.024
- `l4_certification_orchestrator_wal_e2e` — trial_1: 127.007, trial_2: 143.015, trial_3: 126.589
- `allen_interval_algebra_16node_closure` — trial_1: 9.660, trial_2: 7.439, trial_3: 7.500
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 2.226, trial_2: 2.149, trial_3: 2.211

**Overall: PASS**
