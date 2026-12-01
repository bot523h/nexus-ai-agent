# Playground Marketplace — Wave 6 N=3 latency benchmark

- `HEAD` SHA: `18680ac3cd56b187823213ab00ba25d1a58c6033`
- Trials: **3**
- Measured at: 2026-11-29T17:08:01.279102+00:00 on CPython 3.11.2

| # | Path | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |
|---|---|---:|---:|---:|---:|---:|---:|
| a | `bridge_counterfactual_seal` | 3 | 104.418 | 107.830 | 12.315 | 85.000 | 107.830 |
| b | `catalog_build_and_verify` | 3 | 27.081 | 29.446 | 1.414 | 26.922 | 29.446 |
| c | `handoff_token_issue_and_resolve` | 3 | 1.848 | 1.883 | 0.058 | 1.770 | 1.883 |
| d | `l4_verifier_full_chain` | 3 | 138.606 | 146.014 | 4.458 | 138.014 | 146.014 |
| e | `morpheus_appearance_synthesis` | 3 | 30.929 | 31.533 | 0.562 | 30.410 | 31.533 |
| f | `pack_install_chunked_206` | 3 | 42.986 | 45.426 | 1.552 | 42.545 | 45.426 |
| g | `passport_reverify` | 3 | 0.275 | 0.398 | 0.078 | 0.252 | 0.398 |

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

- `bridge_counterfactual_seal` — trial1: 107.830, trial2: 104.418, trial3: 85.000
- `catalog_build_and_verify` — trial1: 29.446, trial2: 26.922, trial3: 27.081
- `handoff_token_issue_and_resolve` — trial1: 1.883, trial2: 1.848, trial3: 1.770
- `l4_verifier_full_chain` — trial1: 138.606, trial2: 146.014, trial3: 138.014
- `morpheus_appearance_synthesis` — trial1: 31.533, trial2: 30.410, trial3: 30.929
- `pack_install_chunked_206` — trial1: 45.426, trial2: 42.545, trial3: 42.986
- `passport_reverify` — trial1: 0.398, trial2: 0.275, trial3: 0.252

**Overall: PASS** — every path measured in every trial.
