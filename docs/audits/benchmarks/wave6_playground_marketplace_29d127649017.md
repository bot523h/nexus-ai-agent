# Playground Marketplace — Wave 6 N=3 latency benchmark

- `HEAD` SHA: `29d12764901781b81fb087738f75a92080ac1c9b`
- Trials: **3**
- Measured at: 2026-11-29T20:57:05.288856+00:00 on CPython 3.11.2

| # | Path | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| a | `bridge_counterfactual_seal` | 3 | 142.835 | 150.558 | 13.225 | 124.789 | 150.558 |
| b | `catalog_build_and_verify` | 3 | 37.137 | 38.088 | 1.991 | 34.263 | 38.088 |
| c | `handoff_token_issue_and_resolve` | 3 | 2.126 | 2.379 | 0.168 | 2.062 | 2.379 |
| d | `l4_verifier_full_chain` | 3 | 188.372 | 222.680 | 21.938 | 181.840 | 222.680 |
| e | `morpheus_appearance_synthesis` | 3 | 46.209 | 62.873 | 9.867 | 45.386 | 62.873 |
| f | `pack_install_chunked_206` | 3 | 49.713 | 58.614 | 6.171 | 46.760 | 58.614 |
| g | `passport_reverify` | 3 | 0.257 | 0.280 | 0.014 | 0.256 | 0.280 |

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

- `bridge_counterfactual_seal` — trial1: 142.835, trial2: 150.558, trial3: 124.789
- `catalog_build_and_verify` — trial1: 38.088, trial2: 37.137, trial3: 34.263
- `handoff_token_issue_and_resolve` — trial1: 2.379, trial2: 2.062, trial3: 2.126
- `l4_verifier_full_chain` — trial1: 188.372, trial2: 222.680, trial3: 181.840
- `morpheus_appearance_synthesis` — trial1: 45.386, trial2: 62.873, trial3: 46.209
- `pack_install_chunked_206` — trial1: 58.614, trial2: 49.713, trial3: 46.760
- `passport_reverify` — trial1: 0.257, trial2: 0.280, trial3: 0.256

**Overall: PASS** — every path measured in every trial.
