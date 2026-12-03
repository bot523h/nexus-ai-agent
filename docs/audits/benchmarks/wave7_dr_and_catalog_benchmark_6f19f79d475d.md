# Wave 7 multi-host DR + catalog runtime — N=3 latency benchmark

- `HEAD` SHA: `6f19f79d475d0cd6354e1a900c1d427f1fd626b8`
- Trials: **3**, iterations per trial: 1
- Measured at: 2026-12-02T09:54:57+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `lease_contention_1000_ops` | 3 | 356.618 | 420.139 | 71.239 | 277.929 | 420.139 |
| W2 | `snapshot_plus_aead_restore_drill` | 3 | 79.047 | 79.720 | 20.387 | 44.078 | 79.720 |
| W3 | `portrait_10_plus_scene_10_ops` | 3 | 295.925 | 302.203 | 35.251 | 238.251 | 302.203 |
| W4 | `omega_atlas_21_kernel_verification` | 3 | 3315.235 | 3328.567 | 164.239 | 3037.666 | 3328.567 |
| W5 | `pwa_offline_206_conformance_5_scenarios` | 3 | 390.518 | 421.032 | 29.570 | 361.902 | 421.032 |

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
- `omega_atlas_21_kernel_verification` — composite_sha256=7ba90a67420b7e687c199eb52378c9a596ad2adc34540f7ef6c10439c801d4de, kernels=21, portfolio_sha256=4e5f99e55b279020525d2f2ca9976b74923a141f88abe1476d2a78cb3f09c773
- `pwa_offline_206_conformance_5_scenarios` — composite_sha256=329fc8335abd5df7bd3900757240fa7c56269df21ecd9aa7681b4319ab4a96dd, scenarios=5

## Per-trial samples (ms)

- `lease_contention_1000_ops` — lease_contention_1000_ops#trial1: 356.618, lease_contention_1000_ops#trial2: 420.139, lease_contention_1000_ops#trial3: 277.929
- `snapshot_plus_aead_restore_drill` — snapshot_plus_aead_restore_drill#trial1: 79.720, snapshot_plus_aead_restore_drill#trial2: 79.047, snapshot_plus_aead_restore_drill#trial3: 44.078
- `portrait_10_plus_scene_10_ops` — portrait_10_plus_scene_10_ops#trial1: 295.925, portrait_10_plus_scene_10_ops#trial2: 302.203, portrait_10_plus_scene_10_ops#trial3: 238.251
- `omega_atlas_21_kernel_verification` — omega_atlas_21_kernel_verification#trial1: 3328.567, omega_atlas_21_kernel_verification#trial2: 3315.235, omega_atlas_21_kernel_verification#trial3: 3037.666
- `pwa_offline_206_conformance_5_scenarios` — pwa_offline_206_conformance_5_scenarios#trial1: 421.032, pwa_offline_206_conformance_5_scenarios#trial2: 390.518, pwa_offline_206_conformance_5_scenarios#trial3: 361.902

**Overall: PASS** — every workload was measured (and passed its own verdict) in every trial.
