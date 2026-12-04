# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `26b7ed4d58ba6b7cb875a491cefc9e158b523bbd`
- Trials: **3**, iterations per trial: 5
- Every figure above is the **pooled time of 5 iterations**.  A single-iteration figure is DERIVED (value / 5) and is not a measurement.
- Measured at: 2026-12-04T08:05:13+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 28.019 | 28.202 | 0.537 | 27.194 | 28.202 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 4.019 | 4.274 | 0.555 | 3.211 | 4.274 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 30.538 | 32.212 | 1.326 | 29.594 | 32.212 |
| W4 | `color_now_wave_three_ops` | 3 | 175.364 | 186.934 | 7.027 | 174.239 | 186.934 |
| W5 | `golden_certification_fifteen` | 3 | 6279.103 | 6424.323 | 225.747 | 5981.486 | 6424.323 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 28.202, queue_reliability_in_flight#trial2: 27.194, queue_reliability_in_flight#trial3: 28.019
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 3.211, l4_proof_engine_seal_verify#trial2: 4.019, l4_proof_engine_seal_verify#trial3: 4.274
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 32.212, stage2b_outbox_replay_invalidate#trial2: 29.594, stage2b_outbox_replay_invalidate#trial3: 30.538
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 186.934, color_now_wave_three_ops#trial2: 174.239, color_now_wave_three_ops#trial3: 175.364
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 6279.103, golden_certification_fifteen#trial2: 5981.486, golden_certification_fifteen#trial3: 6424.323

**Overall: PASS** — every workload measured in every trial.
