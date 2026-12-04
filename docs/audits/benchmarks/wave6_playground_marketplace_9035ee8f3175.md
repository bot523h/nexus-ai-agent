# Playground Marketplace — Wave 6 N=3 latency benchmark

- `HEAD` SHA: `9035ee8f31750e498afd2fc4dce84d1ba24f11e5`
- Trials: **3**
- Measured at: 2026-12-02T12:55:41.601707+00:00 on CPython 3.11.2

| # | Path | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| a | `bridge_counterfactual_seal` | 3 | 127.763 | 152.195 | 16.611 | 120.484 | 152.195 |
| b | `catalog_build_and_verify` | 3 | 35.777 | 43.082 | 4.558 | 34.706 | 43.082 |
| c | `handoff_token_issue_and_resolve` | 3 | 2.125 | 2.799 | 0.394 | 2.108 | 2.799 |
| d | `l4_verifier_full_chain` | 3 | 177.787 | 185.210 | 4.889 | 175.987 | 185.210 |
| e | `morpheus_appearance_synthesis` | 3 | 49.764 | 60.977 | 6.653 | 49.167 | 60.977 |
| f | `pack_install_chunked_206` | 3 | 51.934 | 61.345 | 8.153 | 45.107 | 61.345 |
| g | `passport_reverify` | 3 | 0.272 | 0.299 | 0.024 | 0.252 | 0.299 |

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

- `bridge_counterfactual_seal` — trial1: 152.195, trial2: 127.763, trial3: 120.484
- `catalog_build_and_verify` — trial1: 43.082, trial2: 35.777, trial3: 34.706
- `handoff_token_issue_and_resolve` — trial1: 2.799, trial2: 2.108, trial3: 2.125
- `l4_verifier_full_chain` — trial1: 185.210, trial2: 177.787, trial3: 175.987
- `morpheus_appearance_synthesis` — trial1: 60.977, trial2: 49.764, trial3: 49.167
- `pack_install_chunked_206` — trial1: 61.345, trial2: 51.934, trial3: 45.107
- `passport_reverify` — trial1: 0.272, trial2: 0.299, trial3: 0.252

**Overall: PASS** — every path measured in every trial.
