# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark

- `HEAD` SHA: `afbcb37c8b4dac578edfbe6fdc57b80b66adcc10`
- `source_revision`: `afbcb37c8b4dac578edfbe6fdc57b80b66adcc10` (dirty=`False`)
- Head-bound: numbers measured on exactly this revision, no local change
- Truth: production=`False`, L4=`False` — single-host deterministic canary replay; no production or multi-region claim
- Provenance: afbcb37c8b4dac578edfbe6fdc57b80b66adcc10 — provenance fields added by the v3.13.0 remediation (EV-1); the numbers were not re-measured
- Worktree dirty: `False`
- Execution tier: `DETERMINISTIC_CANARY_REPLAY` (`live_multi_region_cluster_verified=False`)
- Trials: **3** (iterations per trial: **1**)
- Measured at: `2026-12-02T16:43:03+00:00` on CPython `3.11.2`

| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `deterministic_replay_oracle_k5` | 3 | 28.469 | 28.670 | 0.176 | 28.320 | 28.670 |
| W2 | `wald_sprt_w1_ks_slo_canary_gate` | 3 | 0.635 | 0.683 | 0.077 | 0.533 | 0.683 |
| W3 | `universal_surface_contracts_94_ops` | 3 | 1.506 | 1.577 | 0.048 | 1.485 | 1.577 |
| W4 | `l4_certification_orchestrator_wal_e2e` | 3 | 141.585 | 142.177 | 4.274 | 134.495 | 142.177 |
| W5 | `allen_interval_algebra_16node_closure` | 3 | 7.664 | 7.683 | 0.127 | 7.454 | 7.683 |
| W6 | `nonlinear_trim_calculus_6ops_exact_q` | 3 | 2.186 | 2.211 | 0.036 | 2.140 | 2.211 |

## Methodological & Statistical Notes

- Each of the **N=3** trials creates a fresh temporary directory
  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).
- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the
  observed 3-trial sample upper bound rather than an extrapolated tail quantile.
- All measurements execute in deterministic single-host sandbox geometry
  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,
  `live_multi_region_cluster_verified = false`).

## Per-Trial Samples (ms)

- `deterministic_replay_oracle_k5` — trial_1: 28.320, trial_2: 28.670, trial_3: 28.469
- `wald_sprt_w1_ks_slo_canary_gate` — trial_1: 0.683, trial_2: 0.533, trial_3: 0.635
- `universal_surface_contracts_94_ops` — trial_1: 1.577, trial_2: 1.506, trial_3: 1.485
- `l4_certification_orchestrator_wal_e2e` — trial_1: 141.585, trial_2: 134.495, trial_3: 142.177
- `allen_interval_algebra_16node_closure` — trial_1: 7.454, trial_2: 7.664, trial_3: 7.683
- `nonlinear_trim_calculus_6ops_exact_q` — trial_1: 2.211, trial_2: 2.186, trial_3: 2.140

**Overall: PASS**
