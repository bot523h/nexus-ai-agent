# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `e2b46b3f1cf73f9e4bf01ca6a189b24ef753c9b6`
- Trials: **3**, iterations per trial: 5
- Every figure above is the **pooled time of 5 iterations**.  A single-iteration figure is DERIVED (value / 5) and is not a measurement.
- Measured at: 2026-12-04T08:30:40+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 29.353 | 32.526 | 2.563 | 27.452 | 32.526 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 3.470 | 7.893 | 2.642 | 3.178 | 7.893 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 30.734 | 31.714 | 0.664 | 30.448 | 31.714 |
| W4 | `color_now_wave_three_ops` | 3 | 180.626 | 192.879 | 7.386 | 179.606 | 192.879 |
| W5 | `golden_certification_fifteen` | 3 | 6015.872 | 6199.038 | 122.908 | 5965.481 | 6199.038 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 27.452, queue_reliability_in_flight#trial2: 29.353, queue_reliability_in_flight#trial3: 32.526
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 3.470, l4_proof_engine_seal_verify#trial2: 3.178, l4_proof_engine_seal_verify#trial3: 7.893
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 30.734, stage2b_outbox_replay_invalidate#trial2: 30.448, stage2b_outbox_replay_invalidate#trial3: 31.714
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 180.626, color_now_wave_three_ops#trial2: 179.606, color_now_wave_three_ops#trial3: 192.879
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 6015.872, golden_certification_fifteen#trial2: 5965.481, golden_certification_fifteen#trial3: 6199.038

**Overall: PASS** — every workload measured in every trial.
