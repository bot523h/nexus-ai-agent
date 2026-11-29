# Playground Marketplace — Wave 6 N=3 latency benchmark

- `HEAD` SHA: `8a07ba993c342666eb1b60a43bb5183976ca552c`
- Trials: **3**
- Measured at: 2026-11-29T16:59:19.782046+00:00 on CPython 3.11.2

| # | Path | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| a | `bridge_counterfactual_seal` | 3 | 104.556 | 104.849 | 7.614 | 91.517 | 104.849 |
| b | `catalog_build_and_verify` | 3 | 30.371 | 31.303 | 2.598 | 26.409 | 31.303 |
| c | `handoff_token_issue_and_resolve` | 3 | 2.195 | 2.353 | 0.243 | 1.876 | 2.353 |
| d | `l4_verifier_full_chain` | 3 | 147.907 | 149.097 | 3.808 | 141.987 | 149.097 |
| e | `morpheus_appearance_synthesis` | 3 | 33.334 | 35.165 | 1.764 | 31.637 | 35.165 |
| f | `pack_install_chunked_206` | 3 | 43.178 | 45.120 | 3.246 | 38.784 | 45.120 |
| g | `passport_reverify` | 3 | 0.241 | 0.305 | 0.044 | 0.220 | 0.305 |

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

- `bridge_counterfactual_seal` — trial1: 104.556, trial2: 104.849, trial3: 91.517
- `catalog_build_and_verify` — trial1: 31.303, trial2: 26.409, trial3: 30.371
- `handoff_token_issue_and_resolve` — trial1: 2.195, trial2: 1.876, trial3: 2.353
- `l4_verifier_full_chain` — trial1: 147.907, trial2: 149.097, trial3: 141.987
- `morpheus_appearance_synthesis` — trial1: 33.334, trial2: 35.165, trial3: 31.637
- `pack_install_chunked_206` — trial1: 45.120, trial2: 38.784, trial3: 43.178
- `passport_reverify` — trial1: 0.305, trial2: 0.220, trial3: 0.241

**Overall: PASS** — every path measured in every trial.
