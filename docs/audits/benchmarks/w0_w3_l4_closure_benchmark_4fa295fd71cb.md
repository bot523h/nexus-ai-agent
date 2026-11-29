# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `4fa295fd71cb2669880d47921b7f22cd8849297d-dirty` (worktree dirty — numbers describe the working tree)
- Trials: **3**, iterations per trial: 5
- Measured at: 2026-11-29T06:21:10+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 27.377 | 30.481 | 3.114 | 24.254 | 30.481 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 3.255 | 3.290 | 0.678 | 2.098 | 3.290 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 28.446 | 29.996 | 2.167 | 25.715 | 29.996 |
| W4 | `color_now_wave_three_ops` | 3 | 119.322 | 124.647 | 6.484 | 111.745 | 124.647 |
| W5 | `golden_certification_fifteen` | 3 | 4661.290 | 4726.572 | 57.542 | 4611.851 | 4726.572 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 30.481, queue_reliability_in_flight#trial2: 27.377, queue_reliability_in_flight#trial3: 24.254
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 2.098, l4_proof_engine_seal_verify#trial2: 3.255, l4_proof_engine_seal_verify#trial3: 3.290
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 25.715, stage2b_outbox_replay_invalidate#trial2: 29.996, stage2b_outbox_replay_invalidate#trial3: 28.446
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 119.322, color_now_wave_three_ops#trial2: 124.647, color_now_wave_three_ops#trial3: 111.745
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 4661.290, golden_certification_fifteen#trial2: 4726.572, golden_certification_fifteen#trial3: 4611.851

**Overall: PASS** — every workload measured in every trial.
