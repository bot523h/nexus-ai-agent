# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `7e0922aeccea09da2968fa263be841dc26e4dd99`
- Trials: **3**, iterations per trial: 5
- Measured at: 2026-11-30T23:33:26+00:00 on CPython 3.13.15

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 59.262 | 65.380 | 3.772 | 58.498 | 65.380 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 3.348 | 4.066 | 0.534 | 3.022 | 4.066 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 71.341 | 72.404 | 1.631 | 69.202 | 72.404 |
| W4 | `color_now_wave_three_ops` | 3 | 182.022 | 184.780 | 4.170 | 176.585 | 184.780 |
| W5 | `golden_certification_fifteen` | 3 | 10355.583 | 10374.656 | 120.472 | 10157.111 | 10374.656 |

Each trial runs in its own fresh temporary directory, so a later trial is
never warmed by an earlier one.  `p95` is nearest-rank over the pooled
samples (with N=3 that is the maximum observation, which is the honest
answer: an interpolated p95 at N=3 is a number no measurement supports).

**Read the spread, not the point estimate.**  N=3: `max` is the largest of 3 samples and `p95` is by construction the same number, so neither is a tail estimate — they are a sample bound.  The three numbers that carry information at this N are `min` (best case the workload can reach), `median` and `stddev` (how reproducible it is).  A larger N would be needed to make any p95 claim, and this report does not make one.

`W5` is the only workload that spans the others: it drives W0 (gates and
telemetry), W1 (queue), W2 (provenance) and W3 (proof recorder) for all
fifteen priority operations, so it is *not* additive with W1-W4 and must
not be summed with them.

## Per-trial samples (ms)

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 65.380, queue_reliability_in_flight#trial2: 58.498, queue_reliability_in_flight#trial3: 59.262
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 4.066, l4_proof_engine_seal_verify#trial2: 3.022, l4_proof_engine_seal_verify#trial3: 3.348
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 71.341, stage2b_outbox_replay_invalidate#trial2: 69.202, stage2b_outbox_replay_invalidate#trial3: 72.404
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 184.780, color_now_wave_three_ops#trial2: 182.022, color_now_wave_three_ops#trial3: 176.585
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 10355.583, golden_certification_fifteen#trial2: 10157.111, golden_certification_fifteen#trial3: 10374.656

**Overall: PASS** — every workload measured in every trial.
