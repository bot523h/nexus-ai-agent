# Stage 5 Workbench & Memory Benchmarks (v3.13.0)

- measured commit: `8431acbe95f9ebbfdc593b227428f9b2ed508da2`
- worktree clean at measurement: `True`
- trials per workload: `3` (median reported)
- environment: Python `3.11.2`, NumPy `2.4.6`
- platform: `Linux-6.1.158+-x86_64-with-glibc2.36`

| Workload | Median (ms) | Min (ms) | Max (ms) | What it measures |
| --- | ---: | ---: | ---: | --- |
| `timeline_1000_clip_nle` | 152.3 | 144.0 | 163.8 | 1,000-clip exact rational ripple insert/delete + conservation verify |
| `viewer_bt2020_scopes_gamut` | 367.7 | 360.1 | 372.1 | 512x512 BT.2020 luma waveform, RGB parade, CbCr vectorscope, CIE 1976 gamut |
| `myers_revision_comparator` | 26.9 | 26.0 | 37.6 | Myers O(ND) over 500 clips + PSNR/SSIM/CIEDE2000 on a 256x256 frame pair |
| `workbench_vertical_slice_e2e` | 6.8 | 6.2 | 21.9 | Project->Plan->Pin->Compile->Verify->Seal->Decision with idempotent replay |
| `pearl_counterfactual_joseph` | 22.0 | 20.2 | 25.6 | 12-node chain, Joseph abduction + do() surgery + prediction, 200 repetitions |
| `lineage_reconciler_1000_nodes` | 9.9 | 9.3 | 12.0 | 1,000-node provenance DAG orphan/clock-skew/digest reconciliation |

Every number is bound to the commit above: `scripts/benchmark_stage5_workbench_memory.py`
records `git rev-parse HEAD` and `git status --porcelain` at measurement time, so a
`git_worktree_clean: false` entry is evidence that the run measured uncommitted code.
