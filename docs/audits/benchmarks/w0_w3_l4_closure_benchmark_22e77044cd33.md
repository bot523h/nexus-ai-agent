# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `22e77044cd33943e26dc6fb7330fc278533fb4d6`
- Trials: **3**, iterations per trial: 5
- Every figure above is the **pooled time of 5 iterations**.  A single-iteration figure is DERIVED (value / 5) and is not a measurement.
- Measured at: 2026-12-04T08:41:33+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 28.555 | 28.858 | 1.725 | 25.730 | 28.858 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 3.249 | 3.421 | 0.121 | 3.186 | 3.421 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 30.582 | 31.091 | 1.098 | 28.986 | 31.091 |
| W4 | `color_now_wave_three_ops` | 3 | 175.568 | 191.497 | 9.206 | 175.535 | 191.497 |
| W5 | `golden_certification_fifteen` | 3 | 5889.652 | 5918.179 | 24.294 | 5869.854 | 5918.179 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 25.730, queue_reliability_in_flight#trial2: 28.858, queue_reliability_in_flight#trial3: 28.555
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 3.421, l4_proof_engine_seal_verify#trial2: 3.249, l4_proof_engine_seal_verify#trial3: 3.186
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 28.986, stage2b_outbox_replay_invalidate#trial2: 31.091, stage2b_outbox_replay_invalidate#trial3: 30.582
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 175.568, color_now_wave_three_ops#trial2: 175.535, color_now_wave_three_ops#trial3: 191.497
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 5889.652, golden_certification_fifteen#trial2: 5869.854, golden_certification_fifteen#trial3: 5918.179

**Overall: PASS** — every workload measured in every trial.
