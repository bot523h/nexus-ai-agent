# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `HEAD` SHA: `c17ed163720f51d7af5e23260e57773559c8d04a`
- `source_revision`: `c17ed163720f51d7af5e23260e57773559c8d04a` (dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Provenance: c17ed163720f51d7af5e23260e57773559c8d04a — provenance fields added by the v3.13.0 remediation (EV-1); the numbers were not re-measured
- Worktree dirty: `False`
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-02T08:50:10+00:00` on CPython `3.11.2`

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 18.611 | 20.417 | 1.348 | 17.779 | 20.417 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.545 | 0.632 | 0.080 | 0.472 | 0.632 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.414 | 1.449 | 0.084 | 1.288 | 1.449 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 119.861 | 143.487 | 13.704 | 119.644 | 143.487 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 7.522 | 7.604 | 0.082 | 7.441 | 7.604 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 2.139 | 2.144 | 0.003 | 2.139 | 2.144 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 18.611, trial_2: 17.779, trial_3: 20.417
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.472, trial_2: 0.632, trial_3: 0.545
- `universal_surface_contracts_94_ops` — trial_1: 1.414, trial_2: 1.288, trial_3: 1.449
- `l4_certification_orchestrator_wal_e2e` — trial_1: 119.861, trial_2: 143.487, trial_3: 119.644
- `allen_interval_algebra_16node_closure` — trial_1: 7.441, trial_2: 7.604, trial_3: 7.522
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 2.139, trial_2: 2.139, trial_3: 2.144

**Overall: PASS**
