# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `27360bffaf1d5ed472ddfceafbf19caccdcbbadc-dirty` (worktree dirty — numbers describe the working tree)
- Trials: **3**, iterations per trial: 5
- Measured at: 2026-11-30T17:09:53+00:00 on CPython 3.13.15

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 66.745 | 67.051 | 0.479 | 66.111 | 67.051 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 3.173 | 3.988 | 0.504 | 3.068 | 3.988 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 75.331 | 85.984 | 6.632 | 73.812 | 85.984 |
| W4 | `color_now_wave_three_ops` | 3 | 185.574 | 187.937 | 2.214 | 183.512 | 187.937 |
| W5 | `golden_certification_fifteen` | 3 | 11118.841 | 11314.701 | 226.511 | 10863.005 | 11314.701 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 66.745, queue_reliability_in_flight#trial2: 66.111, queue_reliability_in_flight#trial3: 67.051
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 3.988, l4_proof_engine_seal_verify#trial2: 3.068, l4_proof_engine_seal_verify#trial3: 3.173
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 73.812, stage2b_outbox_replay_invalidate#trial2: 75.331, stage2b_outbox_replay_invalidate#trial3: 85.984
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 183.512, color_now_wave_three_ops#trial2: 187.937, color_now_wave_three_ops#trial3: 185.574
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 10863.005, golden_certification_fifteen#trial2: 11314.701, golden_certification_fifteen#trial3: 11118.841

**Overall: PASS** — every workload measured in every trial.
