# The Twenty Constitutional Invariants

These are the rules this repository is held to. Each section names the invariant,
states what it forbids in one line, and gives the command that verifies it.

> **Numbering warning.** Comments inside the source tree say "Invariant N" using
> a *different* numbering (an earlier, longer list). Those inline references have
> not been rewritten — rewriting them would touch a hundred files for no
> behavioural gain, and a reviewer who trusts the number instead of the rule is
> the real hazard. Where a comment and this file disagree, this file and the test
> named below are authoritative. Mismatches found so far: the inline numbers are
> offset by roughly four from position ~6 onward, and several inline numbers
> (e.g. "Invariant 17" in the real-media router) refer to the concurrency rule
> here, not the same item.

---

## 1. Python 3.10+ compatibility

No `typing.Self`, no `enum.StrEnum`, no `datetime.UTC`, no `tomllib`, no
`except*`, no `dir_fd`. Use `datetime.timezone.utc`, `TypeVar`, and
`class X(str, Enum)`.

```
python -m pytest -q tests/architecture/test_python310_surface.py
grep -rnE "typing\.Self|StrEnum|datetime\.UTC|tomllib|except\*|dir_fd" src/
```

## 2. Git sanctity

No `reset --hard`, no `clean -fd`, no `checkout -- .`, no `push --force`, no
`rebase`. Recover a broken tree with a new `git worktree add --detach`.

```
git reflog --date=iso | head -20     # audit trail of what actually moved
git status --short                   # a dirty tree is never committed by accident
```

## 3. Temp cleanup only of your own `mkdtemp` dirs

Never `rm -rf /tmp/*`. Only remove directories matching your own
`tempfile.mkdtemp(prefix=...)` prefix.

```
grep -rn "rm -rf" scripts/ .github/ | grep -v "mkdtemp"
```

## 4. Never purge C-extension modules from `sys.modules`

Removing `numpy`, `scipy`, `cv2`, `av`, `PIL`, `pydantic_core` or `sqlite3` from
`sys.modules` corrupts the interpreter for every later test in the process.

```
grep -rn "sys.modules" src/ scripts/ | grep -E "pop|del " | grep -vE "nexus_ai_agent"
```

## 5. Bytecode defence and the sequential mutation oracle

Mutation runs set `PYTHONDONTWRITEBYTECODE=1` and `sys.dont_write_bytecode`,
purge bytecode caches after every mutant, and restore every file byte-identically.

```
python -m pytest -q tests/unit/test_w11x_hardening_mutations_harness.py
git diff --exit-code     # after any campaign
```

## 6. Version lockstep 3.13.0

`VERSION`, `pyproject.toml`, `CHANGELOG.md` and the package agree, always.

```
python scripts/check_version_lockstep.py
```

## 7. Hotspot governance

`.agents/board.json`, `docs/DECISION_LOG.md`, `OPERATION_TRUTH.json` and
`.github/workflows/ci.yml` are governed files: a change is a decision and is
recorded as one.

```
python -m nexus_ai_agent.nagar --check
```

## 8. Epistemic honesty

`INSUFFICIENT_EVIDENCE` / `ABSTAIN` / `UNOBSERVED` are real verdicts. Synthetic
data is never presented as live. **L4 stays 0** until it is measured.

```
python -m pytest -q tests/architecture/test_operation_truth_gate.py
python -c "import json;print(json.load(open('OPERATION_TRUTH.json'))['levels'])"
```

## 9. Truth lockstep

Generated truth artifacts are regenerated, never hand-edited.

```
python -m nexus_ai_agent.nagar --docs
python -m nexus_ai_agent.nagar --check
python -m nexus_ai_agent.nagar --federation
```

## 10. No test weakening; ≥98% line and branch on touched modules

No skip, no xfail, no tautology, no lowered floor. Coverage on a touched module
is at least 98% on both line and branch.

```
coverage run --branch --source=src/nexus_ai_agent -m pytest <touched tests>
coverage report --include=<module> --show-missing
```

## 11. `mypy --strict` zero errors on touched files

```
mypy --strict <every touched production and test file>
```

## 12. Concurrency

`flock`, SQLite WAL pragmas (`journal_mode=WAL`, `synchronous=FULL`,
`foreign_keys=ON`, `busy_timeout=5000`), short `BEGIN IMMEDIATE`, explicit
connection lifecycle.

```
python -m pytest -q tests/unit/creative/real_media_vertical_slice -k transaction
```

## 13. Crypto hygiene

Redaction, `hmac.compare_digest`, RFC 8785 JCS, persistent keys, lazy heavy
imports, and no key bytes in a database.

```
python -m pytest -q tests/unit/creative/real_media_vertical_slice/test_key_material_never_reaches_the_database.py
```

## 14. Supply chain and paths

Constrained installs, `lstat`/`O_NOFOLLOW`, `fsync` after `replace`, one
authorised input root.

```
python -m pytest -q tests/unit/creative/real_media_vertical_slice/test_media_source_staging.py
```

## 15. Exact rational time

`fractions.Fraction` everywhere time is exact. No floats, no bools. Integer
nanoseconds are acceptable for leases.

```
grep -rn "float(" src/nexus_ai_agent/creative/real_media_vertical_slice/ | grep -v "# "
```

## 16. Numerics and immutability

Kahan–Neumaier summation, PSD checks, Joseph form, frozen dataclasses.

```
python -m pytest -q tests/unit/creative -k "numerics or jitter"
```

## 17. Idempotency, in-transaction RBAC, fail-closed gates

Status order is **401 → 503 → 400/422 → 403**. Authorisation is re-read inside
`BEGIN IMMEDIATE`, before the replay lookup and again before the seal.

```
python -m pytest -q tests/integration/test_auth_before_body_parsing.py
```

## 18. Async safety

A lease is held until the I/O ends, blocking work goes through
`asyncio.to_thread`, and no event loop is closed with live tasks.

```
python -m pytest -q tests/unit -k "asyncio or to_thread"
```

## 19. Single authority

One queue, one execution authority, one revision authority, one provenance
ledger, one passport chain, one session truth, and **one actor/role binding
mechanism** (`resolve_caller_identity` → `AppPrincipal`).

```
grep -rn "resolve_caller_identity" src/nexus_ai_agent/ | wc -l
python -m pytest -q tests/unit/api/test_studio_real_media_slice_identity_binding.py
```

## 20. HEAD-bound evidence and CI trigger safety

Evidence artifacts are bound to a clean tree and an exact commit. A PR body is
never edited while CI runs. Nobody self-merges.

```
python -m pytest -q tests/unit/benchmarks
```
