# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `source_revision`: `096611fd06a6def05559fa855e8a21ed1b7c9a11` (`arena/cd6f2811-nexus-ai-agent`, dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-05T18:36:49+00:00` on CPython `3.11.2`
- Limit: N=3 deterministic single-host replay — **not a production tail estimate**
  and not L4 evidence; the p95 shown is the observed 3-sample upper bound.

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 35.618 | 36.282 | 1.697 | 33.069 | 36.282 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.894 | 0.966 | 0.045 | 0.883 | 0.966 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.967 | 1.971 | 0.049 | 1.884 | 1.971 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 167.305 | 170.827 | 3.962 | 162.918 | 170.827 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 11.479 | 11.488 | 0.046 | 11.404 | 11.488 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 3.190 | 3.235 | 0.040 | 3.155 | 3.235 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 35.618, trial_2: 33.069, trial_3: 36.282
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.966, trial_2: 0.894, trial_3: 0.883
- `universal_surface_contracts_94_ops` — trial_1: 1.967, trial_2: 1.884, trial_3: 1.971
- `l4_certification_orchestrator_wal_e2e` — trial_1: 167.305, trial_2: 170.827, trial_3: 162.918
- `allen_interval_algebra_16node_closure` — trial_1: 11.479, trial_2: 11.404, trial_3: 11.488
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 3.235, trial_2: 3.155, trial_3: 3.190

**Overall: PASS**
