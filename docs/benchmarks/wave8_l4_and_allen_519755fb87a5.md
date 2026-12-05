# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `source_revision`: `519755fb87a53e2d93b029f07a9a43868116fa34` (`arena/cd6f2811-nexus-ai-agent`, dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-05T16:13:20+00:00` on CPython `3.11.2`

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 30.899 | 31.378 | 0.738 | 29.930 | 31.378 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.871 | 0.875 | 0.006 | 0.862 | 0.875 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.801 | 1.830 | 0.038 | 1.755 | 1.830 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 143.705 | 147.413 | 2.597 | 142.409 | 147.413 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 11.486 | 11.962 | 0.317 | 11.360 | 11.962 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 3.059 | 3.134 | 0.050 | 3.040 | 3.134 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 31.378, trial_2: 30.899, trial_3: 29.930
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.875, trial_2: 0.862, trial_3: 0.871
- `universal_surface_contracts_94_ops` — trial_1: 1.830, trial_2: 1.801, trial_3: 1.755
- `l4_certification_orchestrator_wal_e2e` — trial_1: 142.409, trial_2: 143.705, trial_3: 147.413
- `allen_interval_algebra_16node_closure` — trial_1: 11.962, trial_2: 11.360, trial_3: 11.486
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 3.134, trial_2: 3.059, trial_3: 3.040

**Overall: PASS**
