# Stage 5 Workbench & Memory Benchmarks (v3.13.0)

- measured commit: `2fe2e75a2d8e0c5467dc711ecb949da8b67d17ba`
- worktree clean at measurement: `True`
- trials per workload: `3` (median reported)
- environment: Python `3.11.2`, NumPy `2.4.6`
- platform: `Linux-6.1.158+-x86_64-with-glibc2.36`

| Workload | Median (ms) | Min (ms) | Max (ms) | What it measures |
| --- | ---: | ---: | ---: | --- |
| `timeline_1000_clip_nle` | 180.6 | 176.2 | 189.8 | 1,000-clip exact rational ripple insert/delete + conservation verify |
| `viewer_bt2020_scopes_gamut` | 401.9 | 393.6 | 414.3 | 512x512 BT.2020 luma waveform, RGB parade, CbCr vectorscope, CIE 1976 gamut |
| `myers_revision_comparator` | 25.9 | 22.5 | 26.9 | Myers O(ND) over 500 clips + PSNR/SSIM/CIEDE2000 on a 256x256 frame pair |
| `workbench_vertical_slice_e2e` | 154.3 | 150.6 | 170.2 | Project->Plan->Pin->Compile->Verify->Seal->Decision with idempotent replay |
| `pearl_counterfactual_joseph` | 39.0 | 37.8 | 43.3 | 12-node chain, Joseph abduction + do() surgery + prediction, 200 repetitions |
| `lineage_reconciler_1000_nodes` | 9.6 | 9.5 | 10.5 | 1,000-node provenance DAG orphan/clock-skew/digest reconciliation |

Every number is bound to the commit above: `scripts/benchmark_stage5_workbench_memory.py`
records `git rev-parse HEAD` and `git status --porcelain` at measurement time, so a
`git_worktree_clean: false` entry is evidence that the run measured uncommitted code.
