# W0-W3 L4 closure — N=3 latency benchmark

- `HEAD` SHA: `4627da38a0c7860728188a3ef16312c7a20478d2`
- Trials: **3**, iterations per trial: 5
- Every figure above is the **pooled time of 5 iterations**.  A single-iteration figure is DERIVED (value / 5) and is not a measurement.
- Measured at: 2026-12-04T08:20:28+00:00 on CPython 3.11.2

| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| W1 | `queue_reliability_in_flight` | 3 | 28.804 | 28.918 | 1.027 | 27.085 | 28.918 |
| W2 | `l4_proof_engine_seal_verify` | 3 | 3.816 | 6.479 | 1.709 | 3.292 | 6.479 |
| W3 | `stage2b_outbox_replay_invalidate` | 3 | 31.933 | 34.713 | 1.788 | 31.374 | 34.713 |
| W4 | `color_now_wave_three_ops` | 3 | 184.644 | 186.208 | 2.350 | 181.587 | 186.208 |
| W5 | `golden_certification_fifteen` | 3 | 6264.068 | 6318.132 | 64.886 | 6188.931 | 6318.132 |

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

- `queue_reliability_in_flight` — queue_reliability_in_flight#trial1: 27.085, queue_reliability_in_flight#trial2: 28.804, queue_reliability_in_flight#trial3: 28.918
- `l4_proof_engine_seal_verify` — l4_proof_engine_seal_verify#trial1: 3.292, l4_proof_engine_seal_verify#trial2: 6.479, l4_proof_engine_seal_verify#trial3: 3.816
- `stage2b_outbox_replay_invalidate` — stage2b_outbox_replay_invalidate#trial1: 31.374, stage2b_outbox_replay_invalidate#trial2: 34.713, stage2b_outbox_replay_invalidate#trial3: 31.933
- `color_now_wave_three_ops` — color_now_wave_three_ops#trial1: 181.587, color_now_wave_three_ops#trial2: 184.644, color_now_wave_three_ops#trial3: 186.208
- `golden_certification_fifteen` — golden_certification_fifteen#trial1: 6318.132, golden_certification_fifteen#trial2: 6264.068, golden_certification_fifteen#trial3: 6188.931

**Overall: PASS** — every workload measured in every trial.
