# Playground Marketplace — Wave 6 N=3 latency benchmark

- `HEAD` SHA: `2ce15d6af4f1d485a6c2024ee1b385efc73393a6`
- Trials: **3**
- Measured at: 2026-12-01T02:27:56.730378+00:00 on CPython 3.13.15

| # | Path | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| a | `bridge_counterfactual_seal` | 3 | 364.991 | 542.753 | 166.772 | 209.456 | 542.753 |
| b | `catalog_build_and_verify` | 3 | 55.483 | 61.349 | 12.178 | 37.945 | 61.349 |
| c | `handoff_token_issue_and_resolve` | 3 | 5.838 | 5.877 | 0.199 | 5.514 | 5.877 |
| d | `l4_verifier_full_chain` | 3 | 656.694 | 833.002 | 148.036 | 538.862 | 833.002 |
| e | `morpheus_appearance_synthesis` | 3 | 49.372 | 64.005 | 10.747 | 43.054 | 64.005 |
| f | `pack_install_chunked_206` | 3 | 146.362 | 152.341 | 4.530 | 143.456 | 152.341 |
| g | `passport_reverify` | 3 | 0.401 | 0.402 | 0.021 | 0.366 | 0.402 |

Each trial runs in its own fresh temporary directory, so a later trial is
never warmed by an earlier one.  `p95` is nearest-rank over the pooled
samples (with N=3 that is the maximum observation, which is the honest
answer: an interpolated p95 at N=3 is a number no measurement supports).

**Read the spread, not the point estimate.**  N=3: `max` is the largest of 3
samples and `p95` is by construction the same number, so neither is a tail
estimate -- they are a sample bound.  The three numbers that carry
information at this N are `min` (best case the path can reach), `median` and
`stddev` (how reproducible it is).  A larger N would be needed to make any
p95 claim, and this report does not make one.

## Per-trial samples (ms)

- `bridge_counterfactual_seal` — trial1: 542.753, trial2: 364.991, trial3: 209.456
- `catalog_build_and_verify` — trial1: 37.945, trial2: 55.483, trial3: 61.349
- `handoff_token_issue_and_resolve` — trial1: 5.514, trial2: 5.838, trial3: 5.877
- `l4_verifier_full_chain` — trial1: 833.002, trial2: 656.694, trial3: 538.862
- `morpheus_appearance_synthesis` — trial1: 64.005, trial2: 49.372, trial3: 43.054
- `pack_install_chunked_206` — trial1: 143.456, trial2: 152.341, trial3: 146.362
- `passport_reverify` — trial1: 0.402, trial2: 0.401, trial3: 0.366

**Overall: PASS** — every path measured in every trial.
