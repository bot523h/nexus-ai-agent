# Stage 5 Workbench & Memory Benchmarks (v3.13.0)

- measured commit: `ca0d717aea9d5d7323a513dc08f6b3edc45bdbcc`
- worktree clean at measurement: `True`
- trials per workload: `3` (median reported)
- environment: Python `3.11.2`, NumPy `2.4.6`
- platform: `Linux-6.1.158+-x86_64-with-glibc2.36`

| Workload | Median (ms) | Min (ms) | Max (ms) | What it measures |
| --- | ---: | ---: | ---: | --- |
| `timeline_1000_clip_nle` | 172.6 | 169.1 | 174.7 | 1,000-clip exact rational ripple insert/delete + conservation verify |
| `viewer_bt2020_scopes_gamut` | 434.2 | 422.7 | 443.7 | 512x512 BT.2020 luma waveform, RGB parade, CbCr vectorscope, CIE 1976 gamut |
| `myers_revision_comparator` | 35.6 | 32.6 | 35.7 | Myers O(ND) over 500 clips + PSNR/SSIM/CIEDE2000 on a 256x256 frame pair |
| `workbench_vertical_slice_e2e` | 166.8 | 162.5 | 198.8 | Project->Plan->Pin->Compile->Verify->Seal->Decision with idempotent replay |
| `pearl_counterfactual_joseph` | 59.8 | 56.7 | 70.5 | 12-node chain, Joseph abduction + do() surgery + prediction, 200 repetitions |
| `lineage_reconciler_1000_nodes` | 12.5 | 11.3 | 13.2 | 1,000-node provenance DAG orphan/clock-skew/digest reconciliation |

Every number is bound to the commit above: `scripts/benchmark_stage5_workbench_memory.py`
records `git rev-parse HEAD` and `git status --porcelain` at measurement time, so a
`git_worktree_clean: false` entry is evidence that the run measured uncommitted code.
