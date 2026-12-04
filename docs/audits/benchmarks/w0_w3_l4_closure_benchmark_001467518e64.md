# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `001467518e6411d861782fc1d48ea22c337bb095`
- Trials: **3**, iterations per trial: 5
- Every figure above is the **pooled time of 5 iterations**.  A single-iteration figure is DERIVED (value / 5) and is not a measurement.
- Measured at: 2026-12-04T08:04:26+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 29.034 | 77.460 | 28.045 | 28.737 | 77.460 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 5.516 | 5.824 | 1.410 | 3.243 | 5.824 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 36.106 | 84.020 | 28.262 | 34.094 | 84.020 |
| W4 | `color_now_wave_three_ops` | 3 | 181.271 | 197.783 | 10.520 | 178.236 | 197.783 |
| W5 | `golden_certification_fifteen` | 3 | 6005.114 | 7610.574 | 958.148 | 5901.745 | 7610.574 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 77.460, queue_reliability_in_flight#trial2: 28.737, queue_reliability_in_flight#trial3: 29.034
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 3.243, l4_proof_engine_seal_verify#trial2: 5.824, l4_proof_engine_seal_verify#trial3: 5.516
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 84.020, stage2b_outbox_replay_invalidate#trial2: 36.106, stage2b_outbox_replay_invalidate#trial3: 34.094
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 197.783, color_now_wave_three_ops#trial2: 181.271, color_now_wave_three_ops#trial3: 178.236
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 7610.574, golden_certification_fifteen#trial2: 6005.114, golden_certification_fifteen#trial3: 5901.745

**Overall: PASS** — every workload measured in every trial.
