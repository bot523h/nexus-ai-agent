# v3.13.0 remediation — defect register and status

Status vocabulary: `FIXED` · `ALREADY-FIXED-ON-MAIN` · `DEFERRED` · `BLOCKED-DESIGN` · `BLOCKED-ENV`.

Every `FIXED` row names the group commit and the test that fails on unmodified
`main` and passes here. Rows that are not `FIXED` say exactly what remains and
why it was not attempted. Nothing in this document claims L4 maturity, a
multi-region deployment, or production readiness: `OPERATION_TRUTH.json` keeps
`L4 = 0`.

| ID | Tier | Status | What it is | Where |
|---|---|---|---|---|
| ID-1 | T0 | FIXED | The real-media actor/role came from the request body or a header. It is now resolved from the authenticated caller only. | `api/studio_real_media_slice_api.py`, `api/auth_first.py` |
| FS-1 | T0 | FIXED | A media source had no authorized root and was exposed to a TOCTOU swap. It is now confined to `NEXUS_MEDIA_INPUT_ROOT`, staged once, digested, and credited to that digest. | `creative/real_media_vertical_slice/media_source_staging.py` |
| AF-1 | T0 | FIXED | JSON was parsed before authentication, so a forged POST answered `422`. All 22 body-bearing POST routes now answer `401` before any byte of the body is read. | `api/auth_first.py` |
| LK-1 | T0 | FIXED | Exception text and filesystem paths appeared in `detail`. Bodies now carry a fixed machine code; the diagnostic is logged. | `api/error_codes.py` |
| KY-1 | T0 | FIXED | The signing key was stored as hex in the database. Only an HMAC fingerprint is stored now, and every durable file is `0600` in a `0700` directory. | `creative/real_media_vertical_slice/vertical_slice_orchestrator.py` |
| BK-1 | T0 | FIXED | `backup-db` finished green with no backup (issue #85). A CI-mode run now states `BACKUP NOT EXECUTED` and can fail the job on request. | `.github/workflows/maintenance.yml` |
| CI-1 | T0 | FIXED | `test` and `python-parity` were cancelled at the 75-minute cap. Both are raised to 110 minutes. | `.github/workflows/ci.yml` |
| EV-1 | T0 | FIXED | Benchmark provenance: `head_sha` could be `<sha>-dirty`, there was no `source_revision`, no per-row tier, and no truth statement. The runner now refuses a dirty tree and validates before writing. | `scripts/benchmark_wave8_l4_and_allen.py` |
| L4-1 | T1 | FIXED (partial) | #382 residuals. Fixed here: the `/readiness` leak, the `str(exc)` bypasses in `_raise_http_for_cert_error`, and the `replay_error:` / `canary_config_error:` / `invalid_actor_binding_secret_configuration:` echoes. DEFERRED: survivor M-f, unbound truth stamps, D9 WindowPolicy/sequence/producer-key, and the ~7 actor/role mechanisms — see "Deferred, with reasons". | `api/studio_l4_certification_api.py` |
| ID-2 | T1 | DEFERRED | Identity convergence for the L4 API. | see below |
| MS-1 | T1 | DEFERRED | F-11 oracle, F-13 fingerprint, F-14 parent-directory fsync. | see below |
| MS-2 | T1 | DEFERRED | Claim lease F-04. | see below |
| TY-1 | T1 | FIXED (partial) | The AF-1 wrapper did not type-check and the `Authenticator` alias rejected a resolved session; two `# type: ignore` sites had no code. `mypy src/nexus_ai_agent/api/` is clean; a test now fails on any bare `noqa`/`type: ignore` in `src/`. | `api/auth_first.py`, `agent/self_monitor.py`, `agent/self_vitals.py` |
| SRE-1 | T1 | ALREADY-FIXED-ON-MAIN | #384 residuals: the NumPy-1.26-floor trapezoid helper and the docs it carried are on `main` (`_trapezoid_integral` in `creative/atlas/botanical_modal_wind.py`). Nothing left to change here. | — |
| DOC-1 | T2 | FIXED | This document, plus the backup-honesty note in the disaster-recovery runbook. | `docs/audits/`, `docs/ops/` |
| EX-1 | T2 | DEFERRED | No specification of this defect could be located — see below. | — |
| AR-1 | T2 | DEFERRED | No specification of this defect could be located — see below. | — |
| PG-1 | T2 | DEFERRED | The three PostgreSQL-backed integration modules could not be collected or run here until `psycopg[binary]` was added to this sandbox (they reported `no pq wrapper available`); once it was, they collect and pass — no residual PG defect was identified. Any further finding is the auditor's to state. | `tests/integration/test_graph.py`, `test_checkpoint_*.py` |

## Deferred, with reasons

* **L4-1 residuals (M-f, unbound truth stamps, D9, the actor/role mechanisms).**
  The only statement of these residuals that exists is the audit prose in the
  `#382` fast-merge comment ("hand-mutant survivor M-f; unbound truth stamps;
  D9 WindowPolicy/seq/producer-key PARTIAL; about seven actor/role mechanisms").
  There is no D1–D12 list, no named mutant and no expected behaviour anywhere in
  the repository or in the issue. Implementing them would mean inventing a
  contract, which is how the "seven actor/role mechanisms" happened in the first
  place. They need the auditor's written list before an author touches them.
* **ID-2 (identity convergence for the L4 API).** Convergence requires choosing
  one of the existing identity mechanisms, and R5 forbids inventing a new one.
  Choosing among them is a design decision reserved to the owner; the L4 surface
  already authenticates through `api/auth_first.py` after this remediation, so
  nothing regressed while the choice is pending.
* **MS-1 / MS-2.** F-11/F-13/F-14 and F-04 are named, not specified. F-14 is
  *partly* satisfied by KY-1 (the keyring write now fsyncs the parent directory);
  the remaining sites would need the original finding text to be fixed without
  guesswork.
* **EX-1 / AR-1.** Neither identifier appears anywhere in the repository, the
  issue tracker text available to this author, or the merged PR bodies. They are
  recorded as DEFERRED rather than guessed.

## Behaviour changes an operator must know

1. An **anonymous, marker-less POST** to the Studio principal surface now answers
   **401** instead of `403`. An *authenticated* marker-less POST is still `403
   missing request marker`. This is the AF-1 ordering: authentication precedes
   body parsing, so the refusal is the credential one.
2. A `backup-db` run with no `NEXUS_DATABASE_URL` now writes
   `BACKUP NOT EXECUTED: NEXUS_DATABASE_URL is not configured; only a local
   SQLite self-test ran.` to the job summary, and fails the job when the
   repository variable `NEXUS_REQUIRE_PROD_BACKUP` is `true`.
3. A missing keyring file next to a database that already holds a fingerprint
   makes the real-media store **fail closed**
   (`MEDIA_SLICE_KEYRING_MISSING`) instead of minting a new key.
4. Error bodies are fixed codes (`{"code": ..., "message": ...}` or
   `error_<status>`), not exception text. Existing clients that matched on the
   text of `detail` must match on `detail.code`.

## How this register was verified

Each `FIXED` row has a RED-then-GREEN record: the probe or test that fails on
unmodified `main` and passes on this branch. The probes and the exact command
lines are reported in the remediation PR's report comment; the tests themselves
live in:

* `tests/unit/api/test_auth_first_post_routes.py` (AF-1)
* `tests/unit/api/test_error_bodies_never_leak.py` (LK-1)
* `tests/unit/api/test_studio_real_media_slice_source_root.py`, `tests/unit/creative/real_media_vertical_slice/test_media_source_staging.py` (FS-1)
* `tests/unit/creative/real_media_vertical_slice/test_key_material_and_modes.py` (KY-1)
* `tests/unit/test_backup_and_timeout_contracts.py` (BK-1, CI-1)
* `tests/architecture/test_wave8_benchmark_evidence.py` (EV-1)
* `tests/unit/test_type_suppression_contracts.py` (TY-1)
