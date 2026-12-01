# Stage 5 Workbench & Memory Benchmarks (v3.13.0)

- measured commit: `f2a515cb7234c5fdf0077db1976435e2130609ad`
- worktree clean at measurement: `True`
- trials per workload: `3` (median reported)
- environment: Python `3.11.2`, NumPy `2.4.6`
- platform: `Linux-6.1.158+-x86_64-with-glibc2.36`

| Workload | Median (ms) | Min (ms) | Max (ms) | What it measures |
| --- | ---: | ---: | ---: | --- |
| `timeline_1000_clip_nle` | 148.3 | 135.1 | 150.6 | 1,000-clip exact rational ripple insert/delete + conservation verify |
| `viewer_bt2020_scopes_gamut` | 336.6 | 317.8 | 378.4 | 512x512 BT.2020 luma waveform, RGB parade, CbCr vectorscope, CIE 1976 gamut |
| `myers_revision_comparator` | 19.1 | 18.5 | 22.2 | Myers O(ND) over 500 clips + PSNR/SSIM/CIEDE2000 on a 256x256 frame pair |
| `workbench_vertical_slice_e2e` | 5.6 | 5.6 | 18.1 | Project->Plan->Pin->Compile->Verify->Seal->Decision with idempotent replay |
| `pearl_counterfactual_joseph` | 17.9 | 16.5 | 18.6 | 12-node chain, Joseph abduction + do() surgery + prediction, 200 repetitions |
| `lineage_reconciler_1000_nodes` | 7.7 | 7.4 | 8.6 | 1,000-node provenance DAG orphan/clock-skew/digest reconciliation |

Every number is bound to the commit above: `scripts/benchmark_stage5_workbench_memory.py`
records `git rev-parse HEAD` and `git status --porcelain` at measurement time, so a
`git_worktree_clean: false` entry is evidence that the run measured uncommitted code.
