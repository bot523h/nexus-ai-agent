# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `9035ee8f31750e498afd2fc4dce84d1ba24f11e5`
- Trials: **3**, iterations per trial: 5
- Measured at: 2026-12-02T12:55:33+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 30.587 | 31.538 | 0.656 | 30.279 | 31.538 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 6.987 | 7.020 | 2.220 | 3.158 | 7.020 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 30.928 | 36.648 | 3.572 | 30.080 | 36.648 |
| W4 | `color_now_wave_three_ops` | 3 | 184.810 | 188.923 | 6.144 | 176.839 | 188.923 |
| W5 | `golden_certification_fifteen` | 3 | 5941.442 | 6028.380 | 70.399 | 5888.999 | 6028.380 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 30.279, queue_reliability_in_flight#trial2: 31.538, queue_reliability_in_flight#trial3: 30.587
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 3.158, l4_proof_engine_seal_verify#trial2: 7.020, l4_proof_engine_seal_verify#trial3: 6.987
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 30.080, stage2b_outbox_replay_invalidate#trial2: 30.928, stage2b_outbox_replay_invalidate#trial3: 36.648
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 188.923, color_now_wave_three_ops#trial2: 176.839, color_now_wave_three_ops#trial3: 184.810
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 5941.442, golden_certification_fifteen#trial2: 5888.999, golden_certification_fifteen#trial3: 6028.380

**Overall: PASS** — every workload measured in every trial.
