# Playground Marketplace — Wave 6 N=3 latency benchmark

- `HEAD` SHA: `a47ee3b35a0833327abe76f3bf3da473fb5e324d`
- Trials: **3**
- Measured at: 2026-11-30T23:39:03.469248+00:00 on CPython 3.13.15

| # | Path | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| a | `bridge_counterfactual_seal` | 3 | 118.893 | 387.952 | 155.903 | 116.958 | 387.952 |
| b | `catalog_build_and_verify` | 3 | 45.868 | 72.180 | 15.912 | 43.522 | 72.180 |
| c | `handoff_token_issue_and_resolve` | 3 | 5.187 | 5.631 | 0.365 | 4.906 | 5.631 |
| d | `l4_verifier_full_chain` | 3 | 202.022 | 211.622 | 5.688 | 201.536 | 211.622 |
| e | `morpheus_appearance_synthesis` | 3 | 38.050 | 45.539 | 4.368 | 37.901 | 45.539 |
| f | `pack_install_chunked_206` | 3 | 137.992 | 138.254 | 2.344 | 134.070 | 138.254 |
| g | `passport_reverify` | 3 | 0.321 | 0.326 | 0.005 | 0.316 | 0.326 |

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

- `bridge_counterfactual_seal` — trial1: 387.952, trial2: 118.893, trial3: 116.958
- `catalog_build_and_verify` — trial1: 72.180, trial2: 43.522, trial3: 45.868
- `handoff_token_issue_and_resolve` — trial1: 5.631, trial2: 5.187, trial3: 4.906
- `l4_verifier_full_chain` — trial1: 201.536, trial2: 202.022, trial3: 211.622
- `morpheus_appearance_synthesis` — trial1: 45.539, trial2: 38.050, trial3: 37.901
- `pack_install_chunked_206` — trial1: 138.254, trial2: 134.070, trial3: 137.992
- `passport_reverify` — trial1: 0.316, trial2: 0.321, trial3: 0.326

**Overall: PASS** — every path measured in every trial.
