# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `2ce15d6af4f1d485a6c2024ee1b385efc73393a6`
- Trials: **3**, iterations per trial: 5
- Measured at: 2026-12-01T02:28:47+00:00 on CPython 3.13.15

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 75.028 | 76.783 | 5.596 | 66.333 | 76.783 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 4.073 | 5.464 | 1.183 | 3.111 | 5.464 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 81.710 | 82.718 | 1.239 | 80.253 | 82.718 |
| W4 | `color_now_wave_three_ops` | 3 | 190.809 | 242.094 | 30.475 | 187.929 | 242.094 |
| W5 | `golden_certification_fifteen` | 3 | 12204.234 | 12240.968 | 172.901 | 11924.823 | 12240.968 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 66.333, queue_reliability_in_flight#trial2: 75.028, queue_reliability_in_flight#trial3: 76.783
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 4.073, l4_proof_engine_seal_verify#trial2: 3.111, l4_proof_engine_seal_verify#trial3: 5.464
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 82.718, stage2b_outbox_replay_invalidate#trial2: 80.253, stage2b_outbox_replay_invalidate#trial3: 81.710
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 190.809, color_now_wave_three_ops#trial2: 187.929, color_now_wave_three_ops#trial3: 242.094
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 12204.234, golden_certification_fifteen#trial2: 11924.823, golden_certification_fifteen#trial3: 12240.968

**Overall: PASS** — every workload measured in every trial.
