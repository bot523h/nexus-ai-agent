# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `b347714bc05be9d8993b6f633da0da31dcc3a895`
- Trials: **3**, iterations per trial: 5
- Measured at: 2026-12-02T12:54:20+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 29.456 | 37.497 | 5.547 | 26.858 | 37.497 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 3.264 | 7.498 | 2.450 | 3.246 | 7.498 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 35.164 | 46.140 | 6.878 | 33.471 | 46.140 |
| W4 | `color_now_wave_three_ops` | 3 | 185.069 | 188.928 | 4.934 | 179.132 | 188.928 |
| W5 | `golden_certification_fifteen` | 3 | 6184.295 | 6261.604 | 116.814 | 6032.020 | 6261.604 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 26.858, queue_reliability_in_flight#trial2: 37.497, queue_reliability_in_flight#trial3: 29.456
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 3.264, l4_proof_engine_seal_verify#trial2: 7.498, l4_proof_engine_seal_verify#trial3: 3.246
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 33.471, stage2b_outbox_replay_invalidate#trial2: 35.164, stage2b_outbox_replay_invalidate#trial3: 46.140
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 179.132, color_now_wave_three_ops#trial2: 188.928, color_now_wave_three_ops#trial3: 185.069
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 6184.295, golden_certification_fifteen#trial2: 6032.020, golden_certification_fifteen#trial3: 6261.604

**Overall: PASS** — every workload measured in every trial.
