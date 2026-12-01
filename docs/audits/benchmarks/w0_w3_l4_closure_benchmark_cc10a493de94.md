# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `cc10a493de940229eccb3d30d544fc766b031b5d`
- Trials: **3**, iterations per trial: 5
- Measured at: 2026-11-29T20:42:38+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 25.281 | 25.835 | 0.573 | 24.689 | 25.835 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 2.739 | 3.525 | 0.471 | 2.681 | 3.525 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 28.339 | 33.109 | 3.001 | 27.569 | 33.109 |
| W4 | `color_now_wave_three_ops` | 3 | 140.355 | 149.579 | 6.921 | 136.028 | 149.579 |
| W5 | `golden_certification_fifteen` | 3 | 5257.015 | 5441.344 | 229.802 | 4984.565 | 5441.344 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 25.835, queue_reliability_in_flight#trial2: 24.689, queue_reliability_in_flight#trial3: 25.281
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 2.681, l4_proof_engine_seal_verify#trial2: 2.739, l4_proof_engine_seal_verify#trial3: 3.525
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 27.569, stage2b_outbox_replay_invalidate#trial2: 33.109, stage2b_outbox_replay_invalidate#trial3: 28.339
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 136.028, color_now_wave_three_ops#trial2: 149.579, color_now_wave_three_ops#trial3: 140.355
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 5257.015, golden_certification_fifteen#trial2: 5441.344, golden_certification_fifteen#trial3: 4984.565

**Overall: PASS** — every workload measured in every trial.
