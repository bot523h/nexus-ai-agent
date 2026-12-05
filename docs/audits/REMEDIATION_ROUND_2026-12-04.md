# v3.13.0 remediation round — report

**Date:** 2026-12-04 · **Base:** `f463a9f6` (= `origin/main`, PR #383 merge) · **Branch:** `arena/42cf7335-nexus-ai-agent`
**Scope:** the T0 defects found by the post-merge audit of `main`, closed as code with tests, plus the evidence
rule that says a claim is only worth the command that can refute it.
**Status vocabulary:** `FIXED` (code + a test that fails without it), `DEFERRED`, `BLOCKED-ENV`, `BLOCKED-DESIGN`.

Nothing in this document is `FIXED` on the strength of a commit message. Each line names the test or command that
would have gone red on `main`, and the exact output observed here. Where a number is a single-host measurement at
`N=3`, it says so.

---

## 1. What was green on `main` but should not have been

The pre-change probes on an untouched worktree at `f463a9f6` are the reason this round exists:

| Probe | Observed on `main` | Meaning |
|---|---|---|
| (a) shared dashboard bearer + `actor_id` in the JSON body | the body's actor was honoured | any bearer holder could execute as any registered actor |
| (c) `source_path` outside any configured root | `400` with a generic message | the decode path was reachable outside the input root |
| (d) no credentials + invalid JSON on every body-bearing POST | 28 of 44 answered `422` *before* `401` | the credential check ran after body parsing |
| (f) signing key in the ledger | `key_hex` verbatim in the database bytes; `api.db` `0644` | key material in a world-readable file |
| (g) crash after claim | the claim stayed `IN_PROGRESS` and the retry got a permanent `409` | a crashed worker could block a slice forever |
| (e) `/readyz` with an unusable database | `503`, no exception text | already correct; re-checked after the changes |
| (h) unknown operation id | `422` | already correct; re-checked after the changes |

---

## 2. What changed

### G1 · ID-1 — the actor is the verified principal, never the body `FIXED`

`api/studio_real_media_slice_api.py::_caller_actor` resolves the caller with
`resolve_caller_identity()` — the single actor/role binding mechanism of the Studio surface — and passes only the
*principal* across the boundary. The body schema no longer accepts `actor_id`, `actor_role` or `principal_id`
(`422 extra_forbidden`); `X-Studio-Caller-Role` is not read at all, so it cannot grant, deny or oracle a role.
The render role is still the durable `media_slice_actors` row, re-read inside `BEGIN IMMEDIATE`, and the Studio
role scale (`studio_viewer`/`studio_operator`/`studio_admin`) is deliberately **not** translated to the render
scale (`studio_admin`/`renderer`) — the two vocabularies are kept apart rather than silently widened.

*Evidence:* `tests/unit/api/test_studio_real_media_slice_identity_binding.py`,
`tests/unit/creative/real_media_vertical_slice/test_actor_role_authority.py`; mutation mutants R01–R03 (below).

### G2 · FS-1 — one authorised input root, one TOCTOU-safe private copy `FIXED`

`creative/real_media_vertical_slice/media_source_staging.py` resolves `NEXUS_MEDIA_INPUT_ROOT` once, refuses an
unset root with `503 MEDIA_INPUT_ROOT_NOT_CONFIGURED`, and contains the candidate with `realpath` + `commonpath`
plus an `lstat` walk over every component (a symlink inside the root is visible because nothing is followed). The
file is opened **once** with `O_NOFOLLOW`, proved regular and within budget on that descriptor, streamed into a
`0700` staging directory as a `0600` file (1 MiB chunks, SHA-256 as it goes), then the descriptor is `fstat`-ed
again and compared on `(size, mtime_ns, ino, dev)`. Outside-root, missing, symlink, directory and FIFO all answer
one identical `422 SOURCE_REJECTED` — no existence oracle. Only the private staged copy is ever decoded, and the
durable record carries `source_relative_path`, never a server path.

*Evidence:* `test_media_source_staging.py` (19 tests); mutants R04–R08.

### G3 · AF-1 — authenticate before the body is parsed `FIXED`

The PR #383 `_AuthFirstRoute` mechanism was lifted out of the Workbench router into `api/auth_first_route.py` (one
implementation, not a copy) and applied to every credential-protected body-bearing router. It calls the same
`require_studio_caller` the dependencies call, wraps only `POST/PUT/PATCH`, and is side-effect free — no body read,
no identity resolution, no nonce, no SQLite.

**40 of 44 POST routes now answer `401` with zero body bytes read.** The four exceptions are deliberate and pinned
with reasons: `POST /studio/session` (the login itself), `POST /studio/app/api/login` (an upstream-compatible
login), `POST /webhook/telegram` (HMAC *over* the body, so it must read it, and answers its own `401`), and
`POST /creative/video-edit` (`503` until configured).

*Evidence:* `tests/integration/test_auth_before_body_parsing.py`; mutants R09–R10.

### G4 · LK-1 — no HTTP body carries exception text or a filesystem path `FIXED`

Eleven `HTTPException` sites that interpolated an exception caught by a broad `except` now return a fixed machine
code from `api/safe_errors.py` (`{"code": <FIXED_CODE>}`) and log the real exception, with traceback, server-side.
The worst of them handed the caller a workspace path from an `OSError`. An AST guard scans every API module and
fails on `detail=str(exc)`-shaped regressions: **0 offenders**.

*Evidence:* `tests/integration/test_error_bodies_carry_no_exception_text.py` (7 tests, including the AST guard);
mutants R11–R12.

### G6 · KY-1 — signing keys live only in the keyring file `FIXED`

The ledger database no longer contains key material: the keyring is a separate `0600` file in a `0700` directory,
`media_slice_key_fingerprint` is stored instead, a legacy `media_slice_keyring` table is migrated and then dropped
(migration runs in autocommit before `BEGIN IMMEDIATE`, because `VACUUM`/`wal_checkpoint` cannot run inside an
explicit transaction), and the main/`-wal`/`-shm` files are chmod-ed `0600`. A passport written before a restart
still verifies afterwards, and three fail-closed paths refuse rather than regenerate silently.

*Evidence:* `tests/unit/creative/real_media_vertical_slice/test_key_material_never_reaches_the_database.py`
(9 tests) + the renamed keyring tests in `test_vertical_slice_orchestrator.py` (193 slice tests green).

### G7 · BK-1 — the backup job can no longer be green and silent `PARTIAL — owner decision pending`

With no `NEXUS_DATABASE_URL` the job now prints
`BACKUP NOT EXECUTED: NEXUS_DATABASE_URL is not configured; only a local SQLite self-test ran.` and hard-fails
**only** when the repository variable `NEXUS_REQUIRE_PROD_BACKUP == "true"`. A real production backup, retention and a
restore drill remain absent; issue #85 stays open and `docs/ops/PRODUCTION_BACKUP_RUNBOOK.md` states every way the
job can look green without one.

### G8 · CI-1 — caps raised, nothing skipped `FIXED`

`test` and `python-parity` time caps 75 → 110 minutes; the `remediation-guard-mutations` job added. No job was
sharded, retried or deselected to make the caps fit.

### G10 · MT-1 — the new guards are proved by removing them `FIXED`

`scripts/run_remediation_guard_mutations.py`: 12 AST mutants over the four guards, each judged by the suite that owns
that guard, with a green baseline per group, dirty-tree refusal and SHA-256 restoration.

```
12 mutants · 11 VALID_KILL (91.7%) · survived=[] · equivalent=['R07'] · invalid=[] · 73.0s
```

`R07` (the open-time size budget) is *equivalent*, not unkilled: the in-copy budget raises the identical
`SOURCE_TOO_LARGE` code for the same input, so removing it changes when an oversize source is refused, not whether.
It is labelled as such in the harness and in `docs/KNOWN_LIMITATIONS.md §3` rather than tuned until it dies.

**The campaign found three defects in this round's own tests**, all fixed here: the concurrent-writer test could be
satisfied by the size budget instead of the identity comparison (and failed ~1 run in 10 under load); neither the
before/after `fstat` nor the in-copy budget had an assertion that only it could satisfy; and two mutants were
`INVALID`, not silent zero-kills, because the matcher compares against `ast.unparse` output (single quotes).

### G12 · EV-1 — a benchmark artifact is bound to an immutable tree `FIXED`

`nexus_ai_agent/benchmarks/provenance.py` gives the harnesses `ImmutableWorktree` (dirty or moving trees refuse
before measurement; movement after measurement refuses too) and `run_guarded`. `peak_wavefront_ram_mb` is now
labelled with `peak_wavefront_ram_mb_basis` (`ANALYTIC_MODEL`), because it is a model of declared node budgets, not a
measurement. Every artifact regenerated this round states its `head_sha`, its iterations per trial and the derived
`p95` rule. `tests/unit/benchmarks/test_committed_artifacts_state_their_limits.py` is a ratchet: it may only shrink
its grandfathered list, and a newly generated artifact that omits provenance fails immediately.

### G13 · DOC-1 — the documents say what is true `FIXED`

README opening reframed as a deterministic creative-engine platform with Telegram as **one** adapter and an explicit
"What this is not" block (L4 = 0, 12 frames @ 96×64/24 fps, not ready, no multi-region or production claim). New
`docs/CONSTITUTION.md` (20 invariants, each with its verifying command), `docs/KNOWN_LIMITATIONS.md` (11 entries) and
the security notes appended to `docs/ops/DEPLOY_RUNBOOK.md` (shared token is a service credential, not an identity).

---

## 3. Verification actually run on this tree

| Gate | Command | Result |
|---|---|---|
| Version lock-step | `python scripts/check_version_lockstep.py` | `VERSION == pyproject == CHANGELOG == 3.13.0` |
| Lint / format | `ruff check` + `ruff format --check` on every touched path | clean |
| Types | `mypy --strict` on the touched sources + the new harness | no issues |
| Slice + API + benchmarks + the two integration suites | `pytest` on the 12 touched test files | **215 passed**, then **333 passed** after G10's additions |
| Slice suite alone (used by the campaign baseline) | `pytest tests/unit/creative/real_media_vertical_slice …` | **244 passed** |
| Architecture gates | `pytest tests/architecture` | **518 passed** (8 min 07 s) |
| Benchmarks ratchet | `pytest tests/unit/benchmarks` | 19 passed |
| Truth gate | `python -m nexus_ai_agent.diagnostics.truth --format json --fail-on warning` | **0 errors, 0 warnings** |
| Projection | `python -m nexus_ai_agent.nagar --check` | `GREEN — projection and generated docs match the sources` |
| Guard mutations | `python scripts/run_remediation_guard_mutations.py` | 11 killed, 0 survivors, 1 documented equivalent |
| Closure benchmark | `python scripts/benchmark_w0_w3_l4_closure.py` | `PASS`, inside `ImmutableWorktree`, **L4 = 0** |
| Wave 9 benchmark | `python scripts/benchmark_wave9_real_media_slice.py` | clean tree, `iterations_per_trial: 1`, all rows tiered |

### Post-change probes (this branch, fresh temporary state)

| Probe | Result |
|---|---|
| (a) shared bearer + body naming another active actor | `422 extra_forbidden` on `actor_id`/`actor_role` — the body cannot name an actor |
| (b) `X-Studio-Caller-Role: studio_admin` with the shared bearer | `403 unknown actor: studio-session` — the shared credential's principal is not a slice actor, and the header is inert |
| (c) `source_path: ../../etc/hostname` | `422 {"code": "SOURCE_REJECTED", "message": "media source was rejected"}` — no path, no oracle |
| (e) `/readyz` with an unusable database URL | `503 NOT_READY`; the reason is logged server-side only |
| (f) unknown operation id | `422 unknown operations: ['does.not.exist']` — echoes the caller's own input, nothing internal |
| (g) slice store after a run | `api.db` `0600`, no key material in the database bytes |

The route sweep for probe (d) is owned by `tests/integration/test_auth_before_body_parsing.py` (40/44 → `401`), which
is the authoritative count; the ad-hoc sweep in this round could not enumerate the mounted routers reliably and is
not used as evidence.

---

## 4. Deliberately not delivered in this round

These are limits, not bugs. Each is also in `docs/KNOWN_LIMITATIONS.md` with what would have to change.

1. **A production backup and a restore drill.** G7 makes silence impossible; it cannot make a backup exist without
   owner-held secrets and a configured database. Issue #85 remains open.
2. **Invariant 19 is `PARTIAL`** for the real-media slice: the slice keeps a local evidence store and does not claim
   to be the canonical execution authority (recorded decision: option A). A second passport chain (from #381, item
   F-03) is likewise option A and is not unified here.
3. **`IN_PROGRESS` claim leases are advisory.** A crashed worker can leave a claim stuck; the reclaim path is
   deferred (MS-2). The permanent-`409` behaviour observed on `main` is gone, but a stuck claim still needs an
   operator.
4. **The SQLite execution queue is not a production competing-consumer queue.** The PostgreSQL lane remains a
   subset; multi-worker mode is not claimed.
5. **17 of 22 operation ids are unmapped in the capability matrix**, and **R6 remains `UNVERIFIED`**.
6. **N=3 statistics.** Every benchmark number is three samples on one host; the artifacts say so in their own words.
7. **The mutation campaigns cover the modules they name,** not the package. A survivor is a statement about the
   tests.
8. **Three further items from the round's original plan.** The session notes record them only as `G5`, `G9` and
   `G11`; the audit register they were drawn from is no longer resolvable from the notes, so they are **not** claimed
   as done here. If they are the PostgreSQL queue item, the memory-provenance/retention contract, or the webhook
   acknowledgement seam, those are items 3–5 above and remain open.

---

## 5. Honesty notes

* The `401`-before-body guarantee covers the 44 POST routes the app registers **today**; a new route on a router that
  does not opt in is not covered, which is why the integration test asserts the count rather than sampling.
* `peak_wavefront_ram_mb = 8064` is an `ANALYTIC_MODEL` of declared node budgets (the largest sum inside one wavefront
  batch), not a measurement of resident memory. The sibling field says so.
* The G2 symlink and FIFO refusals are indistinguishable from a missing file **by design**; a caller cannot use the
  slice to test whether a path exists.
* G6 removes key material from the database, not from the machine: anyone who can read the keyring file can still
  forge a passport, and a lost keyring makes the ledger unverifiable rather than automatically recoverable.
* The equivalent mutant (R07) is reported as equivalent. A campaign that reported `12/12` here would be reporting a
  number it had engineered.
