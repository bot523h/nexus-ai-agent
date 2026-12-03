# Wave 7 multi-host DR + catalog runtime — N=3 latency benchmark

- `HEAD` SHA: `922f4fcdaa33901b0261f1942694ef1b8104250c`
- Trials: **3**, iterations per trial: 1
- Measured at: 2026-12-02T22:38:50+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `lease_contention_1000_ops` | 3 | 283.952 | 306.061 | 15.370 | 276.511 | 306.061 |
| W2 | `snapshot_plus_aead_restore_drill` | 3 | 49.670 | 50.417 | 1.134 | 48.189 | 50.417 |
| W3 | `portrait_10_plus_scene_10_ops` | 3 | 239.849 | 270.004 | 20.186 | 231.679 | 270.004 |
| W4 | `omega_atlas_21_kernel_verification` | 3 | 3049.988 | 3390.659 | 216.879 | 2987.801 | 3390.659 |
| W5 | `pwa_offline_206_conformance_5_scenarios` | 3 | 388.567 | 402.679 | 13.596 | 375.494 | 402.679 |

Each trial runs in its own fresh temporary directory, so a later trial is
never warmed by an earlier one.  `p95` is nearest-rank over the pooled
samples (with N=3 that is the maximum observation, which is the honest
answer: an interpolated p95 at N=3 is a number no measurement supports).

**Read the spread, not the point estimate.**  N=3: `max` is the largest of 3 samples and `p95` is by construction the same number, so neither is a tail estimate — they are a sample bound.  The three numbers that carry information at this N are `min` (best case the workload can reach), `median` and `stddev` (how reproducible it is).  A larger N would be needed to make any p95 claim, and this report does not make one.

W1 executes 1000 fenced lease operations per trial (acquire / renew / takeover, heartbeat, fence commit, release) over 16 resources and 8 contending hosts on one real SQLite ledger in WAL mode.  W2 is the full disaster-recovery path (consistent cut, independent verification, per-chunk AEAD-256-GCM + HKDF replication, RFC 6962 Merkle audit, clean-room restore drill).  W3 runs all 20 catalog operations on real pixels.  W4 verifies all 21 scientific kernels.  W5 runs the five PWA scenarios.  The workloads are independent and must not be summed.

## Verdict facts recorded per trial

- `lease_contention_1000_ops` — acquired=225, fence_noop=6, fenced=150, fences_advanced=4, heartbeat=200, lease_operations=1000
- `snapshot_plus_aead_restore_drill` — chunks=69, events=12, objects=139
- `portrait_10_plus_scene_10_ops` — composite_sha256={'65a7799e009376d9': '65a7799e009376d9d14894697a7d5a805168854006cd85e1ea1232aad88cca20', 'e33bc77201ea90fb': 'e33bc77201ea90fb38abfdfef53e542242b0f6fc18ebfde2de76a95dd0a3f8f2'}, portrait_operations=10, scene_operations=10
- `omega_atlas_21_kernel_verification` — composite_sha256=7ba90a67420b7e687c199eb52378c9a596ad2adc34540f7ef6c10439c801d4de, kernels=21, portfolio_sha256=4e5f99e55b279020525d2f2ca9976b74923a141f88abe1476d2a78cb3f09c773
- `pwa_offline_206_conformance_5_scenarios` — composite_sha256=329fc8335abd5df7bd3900757240fa7c56269df21ecd9aa7681b4319ab4a96dd, scenarios=5

## Per-trial samples (ms)

- `lease_contention_1000_ops` — lease_contention_1000_ops#trial1: 283.952, lease_contention_1000_ops#trial2: 276.511, lease_contention_1000_ops#trial3: 306.061
- `snapshot_plus_aead_restore_drill` — snapshot_plus_aead_restore_drill#trial1: 50.417, snapshot_plus_aead_restore_drill#trial2: 48.189, snapshot_plus_aead_restore_drill#trial3: 49.670
- `portrait_10_plus_scene_10_ops` — portrait_10_plus_scene_10_ops#trial1: 270.004, portrait_10_plus_scene_10_ops#trial2: 239.849, portrait_10_plus_scene_10_ops#trial3: 231.679
- `omega_atlas_21_kernel_verification` — omega_atlas_21_kernel_verification#trial1: 3390.659, omega_atlas_21_kernel_verification#trial2: 3049.988, omega_atlas_21_kernel_verification#trial3: 2987.801
- `pwa_offline_206_conformance_5_scenarios` — pwa_offline_206_conformance_5_scenarios#trial1: 388.567, pwa_offline_206_conformance_5_scenarios#trial2: 402.679, pwa_offline_206_conformance_5_scenarios#trial3: 375.494

**Overall: PASS** — every workload was measured (and passed its own verdict) in every trial.
