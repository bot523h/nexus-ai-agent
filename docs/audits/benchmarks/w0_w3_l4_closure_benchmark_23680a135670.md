# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `23680a135670212143a5399b96f85f40521fad0c`
- Trials: **3**, iterations per trial: 5
- Every figure above is the **pooled time of 5 iterations**.  A single-iteration figure is DERIVED (value / 5) and is not a measurement.
- Measured at: 2026-12-04T09:18:08+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 27.351 | 31.624 | 2.590 | 26.953 | 31.624 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 3.346 | 4.578 | 0.788 | 3.111 | 4.578 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 29.992 | 30.342 | 0.694 | 29.003 | 30.342 |
| W4 | `color_now_wave_three_ops` | 3 | 177.541 | 183.321 | 4.005 | 175.629 | 183.321 |
| W5 | `golden_certification_fifteen` | 3 | 5978.540 | 6166.356 | 138.771 | 5895.485 | 6166.356 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 27.351, queue_reliability_in_flight#trial2: 26.953, queue_reliability_in_flight#trial3: 31.624
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 3.346, l4_proof_engine_seal_verify#trial2: 3.111, l4_proof_engine_seal_verify#trial3: 4.578
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 29.992, stage2b_outbox_replay_invalidate#trial2: 29.003, stage2b_outbox_replay_invalidate#trial3: 30.342
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 175.629, color_now_wave_three_ops#trial2: 177.541, color_now_wave_three_ops#trial3: 183.321
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 5895.485, golden_certification_fifteen#trial2: 6166.356, golden_certification_fifteen#trial3: 5978.540

**Overall: PASS** — every workload measured in every trial.
