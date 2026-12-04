# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `ad81189dc96b83c013914ccbcf5a265d7247cd6f`
- Trials: **3**, iterations per trial: 5
- Every figure above is the **pooled time of 5 iterations**.  A single-iteration figure is DERIVED (value / 5) and is not a measurement.
- Measured at: 2026-12-04T08:19:05+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 29.215 | 29.584 | 0.532 | 28.535 | 29.584 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 3.490 | 4.347 | 0.603 | 3.184 | 4.347 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 37.251 | 39.077 | 3.452 | 32.397 | 39.077 |
| W4 | `color_now_wave_three_ops` | 3 | 185.999 | 207.270 | 14.745 | 178.946 | 207.270 |
| W5 | `golden_certification_fifteen` | 3 | 6223.317 | 6316.131 | 110.937 | 6095.195 | 6316.131 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 29.215, queue_reliability_in_flight#trial2: 29.584, queue_reliability_in_flight#trial3: 28.535
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 3.490, l4_proof_engine_seal_verify#trial2: 3.184, l4_proof_engine_seal_verify#trial3: 4.347
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 39.077, stage2b_outbox_replay_invalidate#trial2: 32.397, stage2b_outbox_replay_invalidate#trial3: 37.251
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 185.999, color_now_wave_three_ops#trial2: 178.946, color_now_wave_three_ops#trial3: 207.270
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 6223.317, golden_certification_fifteen#trial2: 6316.131, golden_certification_fifteen#trial3: 6095.195

**Overall: PASS** — every workload measured in every trial.
