# v3.13.0 remediation — defect register and status

Status vocabulary: `FIXED` · `ALREADY-FIXED-ON-MAIN` · `DEFERRED` · `BLOCKED-DESIGN` · `BLOCKED-ENV`.

**Read this first.** While this remediation was being written, `main` received a
parallel remediation of the same register (PR #386, merge `7404bd7`). That merge
already ships ID-1, FS-1, AF-1, LK-1, KY-1, BK-1 and CI-1 — with its own tests,
its own mutation re-anchors and its own Wave 9 artifacts. Rather than land a
second implementation of every fix, this branch was forward-merged into `main`
and every conflict was resolved **in favour of `main`**. The rows below
therefore distinguish what `main` already holds from the small set of gaps that
were still open and are closed here.

Nothing in this document claims L4 maturity, a multi-region deployment, or
production readiness: `OPERATION_TRUTH.json` keeps `L4 = 0`.

| ID | Tier | Status | What it is | Where it lives now |
|---|---|---|---|---|
| ID-1 | T0 | ALREADY-FIXED-ON-MAIN | The real-media actor/role came from the body or a header; now from the authenticated caller only. | `api/studio_real_media_slice_api.py` (main), `tests/unit/api/test_studio_real_media_slice_actor_authority.py` |
| FS-1 | T0 | ALREADY-FIXED-ON-MAIN | A media source had no authorized root and was exposed to a TOCTOU swap; now confined to `NEXUS_MEDIA_INPUT_ROOT` and staged once, by digest. | `creative/real_media_vertical_slice/media_source_staging.py` (main) |
| AF-1 | T0 | ALREADY-FIXED-ON-MAIN | JSON was parsed before authentication, so a forged POST answered `422`. | `api/auth_first_route.py` (main) |
| LK-1 | T0 | ALREADY-FIXED-ON-MAIN | Exception text and paths appeared in `detail`; bodies carry fixed codes now. | `api/safe_errors.py` (main) |
| KY-1 | T0 | ALREADY-FIXED-ON-MAIN | The signing key was stored as hex in the database; only a fingerprint is stored now. | `creative/real_media_vertical_slice/vertical_slice_orchestrator.py` (main), `tests/unit/creative/real_media_vertical_slice/test_key_material_never_reaches_the_database.py` |
| BK-1 | T0 | ALREADY-FIXED-ON-MAIN | `backup-db` finished green with no backup (issue #85). It now writes `BACKUP NOT EXECUTED …` to the summary and can fail the job. | `.github/workflows/maintenance.yml` (main) |
| CI-1 | T0 | ALREADY-FIXED-ON-MAIN | `test` and `python-parity` were cancelled at the 75-minute cap; both are 110 now. | `.github/workflows/ci.yml` (main) |
| EV-1 | T0 | FIXED | Benchmark provenance: `head_sha` could be `<sha>-dirty` (a string that names no commit), there was no `source_revision`, no per-row execution tier and no truth statement, and the artifact was written unvalidated. | `scripts/benchmark_wave8_l4_and_allen.py`, `tests/architecture/test_wave8_benchmark_evidence.py` |
| L4-1 | T1 | FIXED (remainder) | #382 residuals. `main` had converted `GET /readiness`; three sites still interpolated the exception: `GET /surface-contracts` (500), `GET /bundles/{id}` (409), `_raise_http_for_cert_error` (401/403/409/400), plus the keyring-colocation 503 that echoed both paths. All now answer `safe_detail(...)` and log via `log_api_failure`. | `api/studio_l4_certification_api.py`, `tests/verification/l4_canary_and_replay/test_l4_1_fixed_codes.py` |
| ID-2 | T1 | DEFERRED | Identity convergence for the L4 API. | see below |
| MS-1 | T1 | DEFERRED | F-11 oracle, F-13 fingerprint, F-14 parent-directory fsync. | see below |
| MS-2 | T1 | DEFERRED | Claim lease F-04. | see below |
| TY-1 | T1 | FIXED (remainder) | The AF-1 wrapper's own annotation residue is fixed on `main` (`auth_first_route.py`). Still open there: two bare `# type: ignore` sites. They now carry `[import-untyped]`, and a test fails on any bare `noqa`/`type: ignore` in `src/`. | `agent/self_monitor.py`, `agent/self_vitals.py`, `tests/unit/test_type_suppression_contracts.py` |
| SRE-1 | T1 | ALREADY-FIXED-ON-MAIN | #384 residuals: the NumPy-1.26-floor trapezoid helper and its docs are on `main`. | `creative/atlas/botanical_modal_wind.py` |
| DOC-1 | T2 | FIXED | This document, plus the backup-honesty note in the disaster-recovery runbook. | `docs/audits/`, `docs/ops/` |
| EX-1 | T2 | DEFERRED | No specification of this defect could be located — see below. | — |
| AR-1 | T2 | DEFERRED | No specification of this defect could be located — see below. | — |
| PG-1 | T2 | DEFERRED | The three PostgreSQL-backed integration modules could not be collected here until `psycopg[binary]` was installed (`no pq wrapper available`); with it they collect and pass. No residual PostgreSQL defect is claimed. | `tests/integration/test_graph.py`, `test_checkpoint_*.py` |

## Deferred, with reasons

* **L4-1 residuals that remain open** — survivor `M-f`, unbound truth stamps,
  D9 `WindowPolicy`/sequence/producer-key, and the "about seven actor/role
  mechanisms". The only statement of these that exists is the `#382` fast-merge
  audit prose; there is no D1–D12 list, no named mutant and no expected
  behaviour in the repository or the issue. Implementing them would mean
  inventing a contract, which is how the seven mechanisms arose.
* **ID-2 (identity convergence for the L4 API).** Convergence requires choosing
  one of the existing identity mechanisms, and the rules forbid inventing a new
  one; the choice is the owner's.
* **MS-1 / MS-2.** F-11/F-13/F-14 and F-04 are named, not specified. F-14 is
  *partly* satisfied by KY-1 on `main` (the keyring write fsyncs the parent
  directory); the remaining sites need the original finding text.
* **EX-1 / AR-1.** Neither identifier appears anywhere in the repository, in the
  issue text available to this author, or in merged PR bodies. Recorded rather
  than guessed.

## Behaviour changes an operator must know

1. The Studio principal surface keeps main's deliberate ordering: an anonymous
   forged POST answers **403** from the marker check *before* any session lookup,
   and an authenticated marker-less POST answers `403 missing request marker`.
   (This branch had briefly asserted 401 there; that was this author's variant,
   not main's decision, and it is not part of this PR.)
2. A `backup-db` run with no `NEXUS_DATABASE_URL` writes `BACKUP NOT EXECUTED` to
   the job summary and fails the job when the repository variable
   `NEXUS_REQUIRE_PROD_BACKUP` is `true`.
3. A missing keyring file next to a database that already holds a fingerprint
   makes the real-media store **fail closed** instead of minting a new key.
4. Error bodies are fixed codes (`{"code": ...}`); clients that matched on the
   *text* of `detail` must match on `detail["code"]`. The L4 surface follows the
   same rule after this PR.

## How this register was verified

* **T0 rows marked `ALREADY-FIXED-ON-MAIN`** were verified by reading the merged
  code and its tests on `main` after the forward-merge, and by the CI run on the
  head of this PR (see the report comment: 28/28 jobs, including
  `test`, `python-parity (3.10/3.11/3.12)`, `execution-core-mutations` and
  `wave9-real-media-mutations`).
* **EV-1** has a RED-then-GREEN record: the runner wrote `<sha>-dirty` before the
  change and now refuses a dirty tree before measuring; the artifact and its
  validator are re-checked by `tests/architecture/test_wave8_benchmark_evidence.py`.
* **L4-1 (remainder)** has a RED-then-GREEN record: the four parametrised cases
  fail on the pre-change module (`detail == str(exc)`) and pass here, and an AST
  guard fails if any `detail=` interpolates an exception again.
* **TY-1 (remainder)** has a source-level guard: the two `import psutil` lines
  carried a bare `# type: ignore` before, and any new bare suppression fails.
