# Stage 5 Workbench & Memory Benchmarks (v3.13.0)

- measured commit: `6515f0348bd8bd330a74465c6175b3cdf67265a3`
- worktree clean at measurement: `True`
- trials per workload: `3` (median reported)
- environment: Python `3.11.2`, NumPy `2.4.6`
- platform: `Linux-6.1.158+-x86_64-with-glibc2.36`

| Workload | Median (ms) | Min (ms) | Max (ms) | What it measures |
| --- | ---: | ---: | ---: | --- |
| `timeline_1000_clip_nle` | 171.1 | 167.8 | 173.9 | 1,000-clip exact rational ripple insert/delete + conservation verify |
| `viewer_bt2020_scopes_gamut` | 425.6 | 414.7 | 440.6 | 512x512 BT.2020 luma waveform, RGB parade, CbCr vectorscope, CIE 1976 gamut |
| `myers_revision_comparator` | 26.9 | 26.3 | 30.2 | Myers O(ND) over 500 clips + PSNR/SSIM/CIEDE2000 on a 256x256 frame pair |
| `workbench_vertical_slice_e2e` | 52.4 | 50.2 | 63.0 | Project->Plan->Pin->Compile->Verify->Seal->Decision with idempotent replay |
| `pearl_counterfactual_joseph` | 29.0 | 28.8 | 35.8 | 12-node chain, Joseph abduction + do() surgery + prediction, 200 repetitions |
| `lineage_reconciler_1000_nodes` | 11.1 | 11.0 | 14.7 | 1,000-node provenance DAG orphan/clock-skew/digest reconciliation |

Every number is bound to the commit above: `scripts/benchmark_stage5_workbench_memory.py`
records `git rev-parse HEAD` and `git status --porcelain` at measurement time, so a
`git_worktree_clean: false` entry is evidence that the run measured uncommitted code.
