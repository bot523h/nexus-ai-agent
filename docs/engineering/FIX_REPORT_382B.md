# FIX-REPORT-382B — Wave 8 Certification Plane, W1–W8

Branch: `arena/078d4127-nexus-ai-agent` · PR #382 · base `main`
Status at time of writing: **PR open, mergeable**, CI `47150909588`
**26/26 jobs green, zero failures** on head `d2eee0b7` -- including
`test (pytest -m "not slow")`, `lint`, `lint-fast` and the full
`python-parity` matrix on 3.10, 3.11 and 3.12.

This file is the long-form evidence record. The Persian summary accompanying the
session message covers the same material briefly.

---

## 1. What was asked, and what was actually found

The brief named waves W1–W12. W1–W4 were pre-specified in detail. From W5 onward
the list itself was not available in this session (it lives in a conversation
whose text did not survive — not in the repo, not in PR #382, not in any doc), so
W5–W8 were **found by audit** rather than invented to fill a template. Each one
below is a defect that was reproduced against real code first, with the
reproduction recorded in the commit.

Nothing is claimed as "fixed" without (a) a behavioural red test that fails on the
pre-fix tree, (b) a mutation that dies only because the fix exists.

## 2. The eight defects

### W1 — keyring `created_at` parsed with a truthy default

`item.get(key, 1)` style defaults meant a missing epoch silently became `1`
instead of failing closed. Replaced with explicit `None` branching, plus
`_parse_created_at_fraction`. **23 tests.**

### W2 — `_strict_float` accepted `bool`, and the verifier imported its own subjects

`True`/`False` are `int` in Python, so they passed numeric validation; `10**400`
raised `OverflowError` out of the route. `independent_l4_verifier.py` also
imported the modules it is supposed to verify independently. **28 tests**, AST
isolation check included (the AST trap: `from a.b.c import d` puts `a.b.c` in
`ImportFrom.module`, never `d`).

### W3 — three write routes disagreed on the unknown-operation status

`/certify-operation` answered `400 unknown_operation_id` while
`/replay-verify` and `/canary-evaluate` answered `422`. Now one
`UNKNOWN_OPERATION` contract with zero ledger rows consumed. **10 tests.**

### W4 — `/readiness` and the ledger path

`Path("postgresql://db/l4").resolve()` on POSIX yields a **relative directory**
named `postgresql:`, so the service certified into a directory nobody would ever
read — and reported ready. M99 reproduces this for real: the mutant run creates
`./postgresql:/db.internal:5432/` containing a keyring, a lockfile and both
SQLite sidecars. Also: `sqlite3.OperationalError` is *not* an `OSError` subclass,
so a directory-in-place-of-file escaped as `500`; and a NUL byte raised `ValueError`
from inside `open`. All three are now a fixed
`503 {"detail":"L4_LEDGER_UNAVAILABLE","error":"L4_LEDGER_UNAVAILABLE"}` with no
path and no errno — the reason goes to the log as
`basename=<name>, sha256_prefix=<12 hex>`. **21 tests.**

### W5 — the body was decoded before authentication

FastAPI validates the body inside dependency solving, so `RequestValidationError`
won the race against `Depends(require_studio_caller)`:

```
POST /certify-operation   body "{not json",  no Authorization  ->  422 json_invalid
POST /certify-operation   body "[]",         no Authorization  ->  401
```

An unauthenticated caller could probe the body contract, and a `401` was only
reachable with a *well-formed* body. `L4AuthenticatedAPIRoute` now authenticates
from raw headers first; a test asserts every mounted route is an instance of it.
The 4×9 matrix also surfaced a NUL byte being accepted inside `operation_id` and
persisted — now `400 nul_byte_in_<field>`, because `os.open`, `sqlite3` and POSIX
tooling each truncate at a different point. **78 tests.**

### W6 — `/canary-evaluate` issued promotion verdicts on unsigned telemetry

```
POST /canary-evaluate   no signature at all       ->  200 PROMOTE_CANARY
POST /canary-evaluate   "hmac-sha256:" + "0"*64   ->  200 PROMOTE_CANARY
```

The same gate certification uses, with signing switched off. Any Studio session
could manufacture the numbers the gate weighs. Fixed — and the interesting part
is *how*, because it took three attempts:

1. the gate folds absent window counters onto the global canary counters and
   signs the folded values; the route signed the raw `None`;
2. the gate omits `None` timestamp keys; the route forwarded them;
3. the signer read `short_window_total` where the gate reads
   `short_window_observations`.

Each produced a `403` for a **correctly signed** request. A suite testing only
"forged signature rejected" passed through all three. So the fix is structural:
one `fold_window_counts`, one `build_telemetry_attestation`, used by gate, route
and exported signer; the tests assert *agreement* on every documented body shape.
**22 tests.**

### W7 — dual control could be satisfied by one person with two spellings

Dual control is `approver_id != certifier_actor_id`. SQLite compares `TEXT`
byte-exactly, so:

```
upsert_actor("app-Drake", role=APPROVER)    # row 1
upsert_actor("APP-DRAKE", role=CERTIFIER)   # row 2, accepted
```

One human approves their own operation under one spelling and certifies under the
other. The resolver returned `(True, "app-Drake")` before the fix. Three layers
now, so the invariant does not rest on one: a write-time rejection naming both
spellings, a `UNIQUE INDEX ... ON (lower(actor_id))` so direct SQL cannot
reintroduce it, and `casefold()` in the comparisons for ledgers built before the
rule. Ids stay case-insensitively unique but are stored exactly as given —
lowercasing would rewrite the provenance of existing approvals. **13 tests.**

### W8 — an approval was a digest nobody could see the payload of

`POST /approve-operation` answered with `{"payload_sha256": "<64 hex>", ...}` and
nothing else. The binding is genuinely sound (an approval for payload A does not
authorise certifying payload B — asserted, so it cannot regress), but the second
person was asked to authorise an operation having been shown only a hash. That is
indistinguishable from rubber-stamping and leaves no evidence anything was
examined. The response now echoes `reviewed_payload` and `payload_bytes` when a
payload was supplied; when only a digest was supplied the keys are *omitted*
rather than null, because an empty payload reads as "the payload is empty".
Deliberate non-goal: no "fetch payload by digest" endpoint — that would turn the
approval table into a read oracle over arbitrary operation payloads. **8 tests.**

## 3. Evidence

| Gate | Result |
|---|---|
| New suites | 23 + 28 + 10 + 21 + 78 + 22 + 13 + 8 = **203 tests** |
| L4 + editorial algebra surface | **275 passed** |
| Touched neighbourhoods (`tests/verification`, editorial algebra, `tests/architecture`, truth/docs gates, NAGAR) | **1109 passed in 590.94s** |
| Mutation campaign `scripts/run_wave8_l4_and_allen_mutations.py` | **110/110 VALID_KILL (100.00%)** |
| `ruff check .` (repo-wide, as CI) | All checks passed |
| `ruff format --check .` (repo-wide, as CI) | 1872 files already formatted |
| `mypy --strict` on every changed module | clean |
| `python -m nexus_ai_agent.nagar --check` | TRUTH GATE: GREEN |
| CI run `47150909588` (head `d2eee0b7`) | **26/26 jobs green, 0 failures** |
| CI run `47134897044` | 23/26 — exposed the two parity failures fixed below |
| CI runs `47129802191`, `47119816818` | 18 green / 0 failures each, cancelled by later pushes |

Every wave has a behavioural RED proof: reverting only the source makes the new
suite fail, restoring makes it pass. Recorded per wave — e.g. W7 `9 failed, 4
passed` → `13 passed`; W6 `10 failed, 12 passed` → `22 passed`.

## 4. Two CI failures that local gates did not catch

Recorded because "it passed locally" is how both of these reached the remote.

**Registry orphans.** The Wave 7 merge from `origin/main` added
`scripts/benchmark_wave7_dr_and_catalog.py` and
`scripts/run_wave7_dr_and_catalog_mutations.py` without rows in
`SCRIPT_DISPOSITION_REGISTRY.md`, so the bijection gate failed. I was running the
L4 surface, not the registry gate. Fixed by adding the rows, with the CI job name
read from the workflow rather than remembered.

**Repo-wide formatting.** CI runs `ruff format --check .` over all 1,873 files.
I had been linting only the two directories I was editing, so one over-long
assertion in the W5 suite kept `lint` and `lint-fast` red for several runs while
every local gate was green. Fixed, and I now run the exact CI invocations.

**The D5 assertion I could not diagnose.** `assert ok_readback is True` failed as
an opaque `assert False is True` on all three interpreters, in the first runs that
reached the full suite -- but never locally: 50 isolated runs, 4-way parallel
contention, and the entire `tests/verification/` tree all pass, and the parity log
artifact is not downloadable from this sandbox. Rather than guess at a fix, the
assertion now reports the target path, whether the file exists, and the bytes
actually read back. It passed on the next run, so the failure remains
**unexplained rather than fixed** — if it recurs, the message will say why.

## 5. The mutant that was deleted rather than kept

M111 was "helper hashes `payload` instead of `dict(payload)`". For any mapping
the two hash identically, so it is an **equivalent mutant**: no behavioural test
can kill it. It was removed and the campaign count left at 110 rather than 111.
Keeping it would have meant either reporting a surviving mutant forever or
writing a test that asserts an implementation detail. A campaign number is only
useful if it is honest.

## 6. Scope notes worth knowing

- `/replay-verify` and `/canary-evaluate` do **not** resolve a ledger. That is
  tested, not accidental, so a future refactor that starts persisting replay
  evidence must change that test on purpose.
- The telemetry signature on `/canary-evaluate` is mandatory. A deployment with
  no `NEXUS_L4_TELEMETRY_HMAC_SECRET` and no ledger gets a fixed
  `503 L4_TELEMETRY_SIGNING_UNCONFIGURED` instead of an unsigned verdict. No
  opt-out flag was added: a documented escape hatch is precisely what gets set in
  staging and forgotten in production.
- Signature verification runs *after* argument validation to preserve the
  documented `401 -> 400/422 -> 403` precedence. Answering `403` for inconsistent
  windows would send the caller to debug HMACs instead of its own numbers.
- `docs/engineering/STUDIO_L4_API_CONTRACTS.md` now publishes these contracts;
  every claim names the test that enforces it.

## 7. What this report does not claim

- It does not claim W9–W12. Those were never identified in this session; inventing
  eight more waves to match a template would produce commits that look like
  progress and are not.
- It does not claim the whole repository is green *from this sandbox*. The full
  local suite is too slow here (~5% in 10 minutes); the authoritative signal is CI
  run `47150909588`, 26/26 jobs, plus the 1109 tests in the touched
  neighbourhoods.
- Platform-level limits (if any) around the `Popen`/`mkdtemp` surface, and the
  per-route cost of `get_bundle` scanning every ledger row to answer a lookup, were
  observed but **not** changed: the first is a product decision, the second is
  fine at certification-plane ledger sizes and would be premature to optimise.
