# Script Disposition Registry

Every script under `scripts/` that exists to *produce evidence* must say who runs
it, what it proves, and what happens if it silently stops running. A script that
is documented as evidence but never executed by a pipeline is the failure mode
this registry exists to prevent: the claim survives, the proof does not.

Two dispositions are recognised:

| Disposition | Meaning |
| --- | --- |
| **CI-executed** | A workflow step runs this script on every pull request. Its status is the evidence. |
| **Operator/local** | The script needs secrets, a GPU, or a human decision. It is not a CI gate; it is run by the operator and its output is committed. |

---

## Stage 5 — Workbench & Memory (v3.13.0)

| Script | Disposition | Workflow / job | What it proves | Failure mode if skipped |
| --- | --- | --- | --- | --- |
| `scripts/run_stage5_workbench_memory_mutations.py` | **CI-executed** | `.github/workflows/ci.yml` → `execution-core-mutations` (detached `mutation-worktree`) | 75 deterministic mutants with **75 unique ids** (40 across `creative/studio_workbench/**`, `W01`–`W40`; 35 across the Stage 5 `memory/**` suite, `M01`–`M38`), each killed by the shipped unit suites. `audit_mutant_ids()` fails closed unless the campaign is 75 probes, 75 distinct ids, 75 distinct anchors, and every id wears the prefix of its own layer; a summary table of all 75 is printed at the end of a run. Ids are stable labels rather than ordinals (`W01`–`W40` is complete; `M01`–`M38` carries three retired gaps, `M10`/`M12`/`M13`, dropped as equivalent mutants), and the table's ordinal column is the authoritative 1..75 enumeration. Every mutant must be a non-equivalent `VALID_KILL`: pytest exits **1**, the output carries no infrastructure marker, an expected node ID appears on a `FAILED` line, and a real assertion/exception effect is present. | The rational-timeline, colorimetric, Myers-diff, idempotency, d-separation, identification, PSD and anytime-validity guards are documented as attacked but never attacked. |
| `scripts/benchmark_stage5_workbench_memory.py` | **Operator/local** (committed output) | — | `N=3` trials across six Stage 5 workloads (1 000-clip timeline algebra, BT.2020 scopes + CIE 1976 gamut, Myers revision comparator, vertical-slice end-to-end, Pearl SCM + Joseph abduction, 1 000-node lineage reconciler), with the measured commit SHA and a clean-worktree assertion baked into the JSON. | Performance claims are unbacked: no artifact ties a number to a commit. |

The PR #378 audit re-pointed eight workbench probes at guards that were
previously unproven, and every one of them is now a *mutation* claim rather than
a test claim: the canonical clip fingerprint (`W40` — a moved or trimmed
`clip-01` must change the request digest), the passport HMAC (`W02`), the render
quality gate (`W03`), CAS content addressing (`W19`), RFC 6962 domain separation
(`W28`), the actor authority gate (`W37`), the revision parent chain (`W36`) and
the idempotency comparison itself (`W34`). The Stage 5 coverage floor that
accompanies them is a workflow step, not a script: `.github/workflows/ci.yml` →
`test` → *Stage 5 workbench + memory coverage floor (99% line+branch)*.

### Harness isolation contract

Both Stage 5 scripts honour the same three rules as the other campaigns, and
`tests/unit/test_stage5_mutation_harness_anchors.py` fails the build if any of
them drifts:

1. **Ids are unique and anchors occur exactly once**, and every mutant still
   parses (`ast.parse`). A duplicated id hides one probe behind another; a
   duplicated anchor silently mutates only the first occurrence.
2. **`PYTHONPATH` is pinned to the tree under mutation.** CI runs the campaign in
   a detached worktree while the package is installed editable; without the pin
   the mutants are written to one tree and imported from another, producing a
   perfect-looking 0/75.
3. **Restore is byte-exact.** Three-layer `.pyc` purge (single cache file,
   `__pycache__` glob, `invalidate_caches`) plus a `finally:` block and a SHA-256
   comparison before and after; a mismatch aborts with exit 4 and the pipeline's
   `git diff --exit-code` step is the second witness.

Execution-core job budget: the job's `timeout-minutes` stays at 30, and
`tests/unit/test_mutation_harness_anchors.py` pins that bound.
