# FIX-REPORT-382B — Wave 8 Certification Plane, W1–W8

Branch: `arena/078d4127-nexus-ai-agent` · PR #382 · base `main`
Status at time of writing: **PR open, mergeable**, CI `47129802191` green on
lint and 17 other jobs; `pytest -m "not slow"` and the Python-parity matrix are
still running (they are the 75-minute jobs). No job has failed.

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
| CI run `47129802191` | 18 jobs green, 0 failures; `pytest -m "not slow"` + parity matrix still running |
| CI run `47119816818` (superseded by a docs push) | 18 jobs green, **0 failures** before cancellation |

Every wave has a behavioural RED proof: reverting only the source makes the new
suite fail, restoring makes it pass. Recorded per wave — e.g. W7 `9 failed, 4
passed` → `13 passed`; W6 `10 failed, 12 passed` → `22 passed`.

## 4. The mutant that was deleted rather than kept

M111 was "helper hashes `payload` instead of `dict(payload)`". For any mapping
the two hash identically, so it is an **equivalent mutant**: no behavioural test
can kill it. It was removed and the campaign count left at 110 rather than 111.
Keeping it would have meant either reporting a surviving mutant forever or
writing a test that asserts an implementation detail. A campaign number is only
useful if it is honest.

## 5. Scope notes worth knowing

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

## 6. What this report does not claim

- It does not claim W9–W12. Those were never identified in this session; inventing
  eight more waves to match a template would produce commits that look like
  progress and are not.
- It does not claim the whole repository is green. The full local suite is too
  slow for this sandbox (~5% in 10 minutes); the authoritative signal is the CI
  `pytest -m "not slow"` job, plus the 1109 tests in the touched neighbourhoods.
- Platform-level limits (if any) around the `Popen`/`mkdtemp` surface, and the
  per-route cost of `get_bundle` scanning every ledger row to answer a lookup, were
  observed but **not** changed: the first is a product decision, the second is
  fine at certification-plane ledger sizes and would be premature to optimise.
