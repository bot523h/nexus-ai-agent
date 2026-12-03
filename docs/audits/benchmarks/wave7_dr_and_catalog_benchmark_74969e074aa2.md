# Wave 7 multi-host DR + catalog runtime — N=3 latency benchmark

- `HEAD` SHA: `74969e074aa2a76549d4620908d69e608f863e03-dirty` (worktree dirty — numbers describe the working tree)
- Trials: **3**, iterations per trial: 1
- Measured at: 2026-12-01T16:27:16+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `lease_contention_1000_ops` | 3 | 249.099 | 271.274 | 14.692 | 243.489 | 271.274 |
| W2 | `snapshot_plus_aead_restore_drill` | 3 | 42.823 | 47.503 | 2.791 | 42.527 | 47.503 |
| W3 | `portrait_10_plus_scene_10_ops` | 3 | 236.218 | 271.747 | 27.400 | 217.851 | 271.747 |
| W4 | `omega_atlas_21_kernel_verification` | 3 | 3085.502 | 3355.306 | 228.651 | 2900.641 | 3355.306 |
| W5 | `pwa_offline_206_conformance_5_scenarios` | 3 | 345.233 | 399.207 | 33.185 | 338.769 | 399.207 |

Each trial runs in its own fresh temporary directory, so a later trial is
never warmed by an earlier one.  `p95` is nearest-rank over the pooled
samples (with N=3 that is the maximum observation, which is the honest
answer: an interpolated p95 at N=3 is a number no measurement supports).

**Read the spread, not the point estimate.**  N=3: `max` is the largest of 3 samples and `p95` is by construction the same number, so neither is a tail estimate — they are a sample bound.  The three numbers that carry information at this N are `min` (best case the workload can reach), `median` and `stddev` (how reproducible it is).  A larger N would be needed to make any p95 claim, and this report does not make one.

W1 executes 1000 fenced lease operations per trial (acquire / renew / takeover, heartbeat, fence commit, release) over 16 resources and 8 contending hosts on one real SQLite ledger in WAL mode.  W2 is the full disaster-recovery path (consistent cut, independent verification, per-chunk AEAD-256-GCM + HKDF replication, RFC 6962 Merkle audit, clean-room restore drill).  W3 runs all 20 catalog operations on real pixels.  W4 verifies all 21 scientific kernels.  W5 runs the five PWA scenarios.  The workloads are independent and must not be summed.

## Verdict facts recorded per trial

- `lease_contention_1000_ops` — acquired=225, fence_noop=6, fenced=150, fences_advanced=4, heartbeat=200, lease_operations=1000
- `snapshot_plus_aead_restore_drill` — chunks=69, events=12, objects=139
- `portrait_10_plus_scene_10_ops` — composite_sha256={'e33bc77201ea90fb': 'e33bc77201ea90fb38abfdfef53e542242b0f6fc18ebfde2de76a95dd0a3f8f2', '65a7799e009376d9': '65a7799e009376d9d14894697a7d5a805168854006cd85e1ea1232aad88cca20'}, portrait_operations=10, scene_operations=10
- `omega_atlas_21_kernel_verification` — composite_sha256=b8d7637803eeb7ac311713ae4200015e569946952aa6f61b23b3d8bcf7cc01e9, kernels=21, portfolio_sha256=4e5f99e55b279020525d2f2ca9976b74923a141f88abe1476d2a78cb3f09c773
- `pwa_offline_206_conformance_5_scenarios` — composite_sha256=329fc8335abd5df7bd3900757240fa7c56269df21ecd9aa7681b4319ab4a96dd, scenarios=5

## Per-trial samples (ms)

- `lease_contention_1000_ops` — lease_contention_1000_ops#trial1: 271.274, lease_contention_1000_ops#trial2: 249.099, lease_contention_1000_ops#trial3: 243.489
- `snapshot_plus_aead_restore_drill` — snapshot_plus_aead_restore_drill#trial1: 47.503, snapshot_plus_aead_restore_drill#trial2: 42.527, snapshot_plus_aead_restore_drill#trial3: 42.823
- `portrait_10_plus_scene_10_ops` — portrait_10_plus_scene_10_ops#trial1: 271.747, portrait_10_plus_scene_10_ops#trial2: 217.851, portrait_10_plus_scene_10_ops#trial3: 236.218
- `omega_atlas_21_kernel_verification` — omega_atlas_21_kernel_verification#trial1: 3355.306, omega_atlas_21_kernel_verification#trial2: 2900.641, omega_atlas_21_kernel_verification#trial3: 3085.502
- `pwa_offline_206_conformance_5_scenarios` — pwa_offline_206_conformance_5_scenarios#trial1: 345.233, pwa_offline_206_conformance_5_scenarios#trial2: 399.207, pwa_offline_206_conformance_5_scenarios#trial3: 338.769

**Overall: PASS** — every workload was measured (and passed its own verdict) in every trial.
