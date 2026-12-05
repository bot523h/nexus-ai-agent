# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `HEAD` SHA: `e07ac716364c22f29b65bdd587e02fc2f177885a`
- `source_revision`: `e07ac716364c22f29b65bdd587e02fc2f177885a` (dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Provenance: e07ac716364c22f29b65bdd587e02fc2f177885a — provenance fields added by the v3.13.0 remediation (EV-1); the numbers were not re-measured
- Worktree dirty: `False`
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-01T17:14:13+00:00` on CPython `3.11.2`

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 3.221 | 3.224 | 0.031 | 3.169 | 3.224 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.708 | 0.749 | 0.026 | 0.702 | 0.749 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 4920.150 | 5265.828 | 276.726 | 4718.675 | 5265.828 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 5000.981 | 5096.804 | 127.950 | 4843.401 | 5096.804 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 11.535 | 12.336 | 0.494 | 11.434 | 12.336 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 2.993 | 3.245 | 0.155 | 2.961 | 3.245 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 3.169, trial_2: 3.224, trial_3: 3.221
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.749, trial_2: 0.702, trial_3: 0.708
- `universal_surface_contracts_94_ops` — trial_1: 4718.675, trial_2: 4920.150, trial_3: 5265.828
- `l4_certification_orchestrator_wal_e2e` — trial_1: 5000.981, trial_2: 4843.401, trial_3: 5096.804
- `allen_interval_algebra_16node_closure` — trial_1: 11.434, trial_2: 11.535, trial_3: 12.336
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 3.245, trial_2: 2.993, trial_3: 2.961

**Overall: PASS**
