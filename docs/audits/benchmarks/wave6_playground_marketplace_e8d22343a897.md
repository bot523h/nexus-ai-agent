# Playground Marketplace — Wave 6 N=3 latency benchmark

- `HEAD` SHA: `e8d22343a897edbc8577c24c30f0c8ecb279c8ce`
- Trials: **3**
- Measured at: 2026-12-02T12:55:07.461464+00:00 on CPython 3.11.2

| # | Path | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| a | `bridge_counterfactual_seal` | 3 | 120.803 | 140.933 | 11.667 | 120.646 | 140.933 |
| b | `catalog_build_and_verify` | 3 | 34.444 | 38.485 | 2.466 | 34.016 | 38.485 |
| c | `handoff_token_issue_and_resolve` | 3 | 2.203 | 2.633 | 0.329 | 1.986 | 2.633 |
| d | `l4_verifier_full_chain` | 3 | 182.138 | 182.497 | 0.276 | 181.954 | 182.497 |
| e | `morpheus_appearance_synthesis` | 3 | 44.886 | 44.912 | 0.149 | 44.642 | 44.912 |
| f | `pack_install_chunked_206` | 3 | 47.006 | 58.330 | 7.021 | 45.476 | 58.330 |
| g | `passport_reverify` | 3 | 0.259 | 0.286 | 0.018 | 0.253 | 0.286 |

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

- `bridge_counterfactual_seal` — trial1: 140.933, trial2: 120.646, trial3: 120.803
- `catalog_build_and_verify` — trial1: 38.485, trial2: 34.444, trial3: 34.016
- `handoff_token_issue_and_resolve` — trial1: 2.633, trial2: 2.203, trial3: 1.986
- `l4_verifier_full_chain` — trial1: 182.497, trial2: 181.954, trial3: 182.138
- `morpheus_appearance_synthesis` — trial1: 44.912, trial2: 44.886, trial3: 44.642
- `pack_install_chunked_206` — trial1: 58.330, trial2: 47.006, trial3: 45.476
- `passport_reverify` — trial1: 0.286, trial2: 0.253, trial3: 0.259

**Overall: PASS** — every path measured in every trial.
