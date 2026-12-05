# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `source_revision`: `5d75ce83fc1ad0ab8573cc2fce31c261d4dab7b6` (`arena/cd6f2811-nexus-ai-agent`, dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-05T20:43:26+00:00` on CPython `3.11.2`
- Limit: N=3 deterministic single-host replay — **not a production tail estimate**
  and not L4 evidence; the p95 shown is the observed 3-sample upper bound.

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 31.460 | 33.361 | 1.317 | 30.831 | 33.361 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.856 | 0.883 | 0.050 | 0.786 | 0.883 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.821 | 1.846 | 0.053 | 1.743 | 1.846 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 148.742 | 148.949 | 0.362 | 148.245 | 148.949 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 11.130 | 11.754 | 0.369 | 11.099 | 11.754 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 3.045 | 3.127 | 0.078 | 2.971 | 3.127 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 30.831, trial_2: 31.460, trial_3: 33.361
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.883, trial_2: 0.856, trial_3: 0.786
- `universal_surface_contracts_94_ops` — trial_1: 1.846, trial_2: 1.743, trial_3: 1.821
- `l4_certification_orchestrator_wal_e2e` — trial_1: 148.245, trial_2: 148.949, trial_3: 148.742
- `allen_interval_algebra_16node_closure` — trial_1: 11.099, trial_2: 11.130, trial_3: 11.754
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 3.127, trial_2: 3.045, trial_3: 2.971

**Overall: PASS**
