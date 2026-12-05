# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `source_revision`: `a8343478754611c98b13575ba0b7fbdae14e29b1` (`arena/cd6f2811-nexus-ai-agent`, dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-05T11:12:23+00:00` on CPython `3.11.2`

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 31.503 | 31.708 | 0.179 | 31.352 | 31.708 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.811 | 0.906 | 0.070 | 0.770 | 0.906 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.690 | 1.782 | 0.055 | 1.685 | 1.782 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 153.483 | 187.216 | 21.056 | 148.518 | 187.216 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 11.666 | 11.918 | 0.313 | 11.296 | 11.918 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 3.055 | 3.062 | 0.032 | 3.003 | 3.062 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 31.708, trial_2: 31.503, trial_3: 31.352
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.770, trial_2: 0.906, trial_3: 0.811
- `universal_surface_contracts_94_ops` — trial_1: 1.782, trial_2: 1.685, trial_3: 1.690
- `l4_certification_orchestrator_wal_e2e` — trial_1: 148.518, trial_2: 153.483, trial_3: 187.216
- `allen_interval_algebra_16node_closure` — trial_1: 11.918, trial_2: 11.296, trial_3: 11.666
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 3.055, trial_2: 3.003, trial_3: 3.062

**Overall: PASS**
