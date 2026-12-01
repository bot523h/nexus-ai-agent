# Playground Marketplace — Wave 6 N=3 latency benchmark

- `HEAD` SHA: `27360bffaf1d5ed472ddfceafbf19caccdcbbadc-dirty`
- Trials: **3**
- Measured at: 2026-11-30T17:10:00.920154+00:00 on CPython 3.13.15

| # | Path | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| a | `bridge_counterfactual_seal` | 3 | 110.906 | 137.405 | 17.629 | 104.015 | 137.405 |
| b | `catalog_build_and_verify` | 3 | 42.390 | 43.179 | 3.916 | 36.036 | 43.179 |
| c | `handoff_token_issue_and_resolve` | 3 | 5.571 | 5.761 | 0.158 | 5.447 | 5.761 |
| d | `l4_verifier_full_chain` | 3 | 211.889 | 217.683 | 7.476 | 202.849 | 217.683 |
| e | `morpheus_appearance_synthesis` | 3 | 37.020 | 37.788 | 0.469 | 36.938 | 37.788 |
| f | `pack_install_chunked_206` | 3 | 142.337 | 147.546 | 5.220 | 137.106 | 147.546 |
| g | `passport_reverify` | 3 | 0.311 | 0.338 | 0.016 | 0.311 | 0.338 |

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

- `bridge_counterfactual_seal` — trial1: 137.405, trial2: 104.015, trial3: 110.906
- `catalog_build_and_verify` — trial1: 36.036, trial2: 43.179, trial3: 42.390
- `handoff_token_issue_and_resolve` — trial1: 5.761, trial2: 5.571, trial3: 5.447
- `l4_verifier_full_chain` — trial1: 202.849, trial2: 217.683, trial3: 211.889
- `morpheus_appearance_synthesis` — trial1: 37.788, trial2: 36.938, trial3: 37.020
- `pack_install_chunked_206` — trial1: 137.106, trial2: 147.546, trial3: 142.337
- `passport_reverify` — trial1: 0.338, trial2: 0.311, trial3: 0.311

**Overall: PASS** — every path measured in every trial.
