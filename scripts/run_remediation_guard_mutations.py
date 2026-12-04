#!/usr/bin/env python3
"""Mutation campaign for the remediation guards (G1, G2, G3, G4).

The Wave 9 campaign (``run_wave9_real_media_slice_mutations.py``) proves the
*engine* of the media slice is load-bearing.  It says nothing about the four
guard modules this remediation added or rewrote, because the guards live on the
HTTP boundary, in the staging helper and in the error translator, and each one
has its own focused suite.  A guard with no mutant is a guard nobody has tried
to remove.

This campaign therefore re-uses that harness's AST machinery -- one
implementation of "parse the real module, change one node, unparse it" -- and
adds:

* **per-mutant test target** -- a staging mutant is judged by the staging suite,
  an auth-order mutant by the auth-order suite.  Judging every mutant with one
  large suite makes a kill ambiguous: it may be the wrong test that failed.
* **per-group baselines** -- each group's unmutated run must be green before any
  mutant in that group is attempted, so a pre-existing failure cannot be read as
  a kill.
* **dirty-tree refusal** -- the campaign is meaningless if the bytes it mutates
  are not the committed bytes, so a modified or untracked target aborts before
  the first mutant.
* **sandbox copy, never the live tree** -- the whole working tree is copied into
  a ``mktemp -d`` sandbox and every baseline and mutant runs against that copy.
  The live checkout is never written to, so an interrupted or crashed campaign
  cannot leave the tree mutated.
* **SHA-256 restoration** -- original bytes are kept in memory, restored in a
  ``finally`` block inside the sandbox, and re-hashed; the sandbox is byte-identical
  after each mutant even if a mutant crashes the interpreter, and the sandbox is
  deleted at the end.

A mutant is ``VALID_KILL`` when the focused suite exits non-zero.  ``SURVIVED``
is a real finding: the guard is not load-bearing for any committed assertion,
and the honest response is a new negative control, not a quieter mutant.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any, Final

_SCRIPT: Final[Path] = Path(__file__).resolve()
ROOT: Final[Path] = _SCRIPT.parents[1]

# Directories that must never be copied into the mutant sandbox: they are either
# the live VCS state, generated caches, or the editable-install location, and
# copying them would either bloat the sandbox or shadow the mutated tree.
_COPY_IGNORE: Final[set[str]] = {
    ".git",
    ".github",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".tox",
    ".nox",
    "node_modules",
    ".next",
    ".venv",
    "venv",
    ".coverage",
    "htmlcov",
    "data",
}


def _make_copy() -> Path:
    """Copy the whole working tree into a fresh ``mktemp -d`` sandbox.

    The campaign mutates *this* copy, never the live tree.  The copy is a full
    tree (``src``, ``tests``, ``scripts``, ``pyproject.toml`` and the repo
    ``conftest.py``) so the focused suites and imports resolve exactly as they
    do in the checkout, with ``PYTHONPATH`` pinned to the copy's ``src``.
    """
    dest = Path(tempfile.mkdtemp(prefix="nx-guard-mutants-"))
    # ``shutil.copytree`` with an ignore-set function copies the tracked tree
    # minus the entries above; ``symlinks=True`` keeps any symlinked fixture
    # material intact rather than dereferencing it.
    shutil.copytree(
        ROOT,
        dest,
        ignore=lambda _dir, names: {n for n in names if n in _COPY_IGNORE},
        symlinks=True,
        dirs_exist_ok=True,
    )
    return dest


def _copy_env(copy: Path) -> dict[str, str]:
    """``test_env`` but with ``PYTHONPATH`` pinned to the sandbox copy's src."""
    environment = test_env()
    source = str(copy / "src")
    existing = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = source + (os.pathsep + existing if existing else "")
    return environment


def _load_wave9() -> Any:
    """Import the Wave 9 harness as a module so the AST machinery is shared."""
    base = _SCRIPT.with_name("run_wave9_real_media_slice_mutations.py")
    spec = spec_from_file_location("_nx_wave9_mutations", base)
    if spec is None or spec.loader is None:  # pragma: no cover - packaging error
        raise SystemExit(f"cannot load the Wave 9 harness from {base}")
    module = module_from_spec(spec)
    # ``dataclasses`` resolves a class's annotations through ``sys.modules``, so the
    # module has to be registered before it is executed.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


wave9: Any = _load_wave9()
Mutation: Any = wave9.Mutation
apply_mutation: Any = wave9.apply_mutation
test_env: Any = wave9._test_env

MODULES: Final[dict[str, str]] = {
    "slice_api": "src/nexus_ai_agent/api/studio_real_media_slice_api.py",
    "orchestrator": (
        "src/nexus_ai_agent/creative/real_media_vertical_slice/vertical_slice_orchestrator.py"
    ),
    "staging": "src/nexus_ai_agent/creative/real_media_vertical_slice/media_source_staging.py",
    "auth_first": "src/nexus_ai_agent/api/auth_first_route.py",
    "trim_api": "src/nexus_ai_agent/api/studio_editorial_trim_api.py",
    "l4_api": "src/nexus_ai_agent/api/studio_l4_certification_api.py",
}

SUITES: Final[dict[str, tuple[str, ...]]] = {
    "slice": (
        "tests/unit/creative/real_media_vertical_slice",
        "tests/unit/api/test_studio_real_media_slice_api.py",
        "tests/unit/api/test_studio_real_media_slice_actor_authority.py",
        "tests/unit/api/test_studio_real_media_slice_identity_binding.py",
    ),
    "authorder": ("tests/integration/test_auth_before_body_parsing.py",),
    "leaks": ("tests/integration/test_error_bodies_carry_no_exception_text.py",),
}


@dataclass(frozen=True)
class Mutant:
    """One intended regression, with the suite that is supposed to notice it."""

    id: str
    guard: str
    module: str
    suite: str
    function: str
    kind: str
    match: Any = None
    arg: Any = None
    index: int = 0
    description: str = ""
    equivalent: bool = False
    why: str = ""

    def as_mutation(self) -> Any:
        return Mutation(
            id=self.id,
            module=self.module,
            function=self.function,
            kind=self.kind,
            match=self.match,
            arg=self.arg,
            index=self.index,
            description=self.description,
        )


MUTANTS: Final[tuple[Mutant, ...]] = (
    # ---------------------------------------------------------------- G1 / ID-1
    Mutant(
        id="R01",
        guard="G1",
        module="slice_api",
        suite="slice",
        function="_caller_actor",
        kind="replace_stmt",
        match="assurance = IDENTITY_ASSURANCE_GATEWAY if",
        arg="assurance = IDENTITY_ASSURANCE_GATEWAY",
        description="report every caller as gateway-asserted (overstate identity)",
    ),
    Mutant(
        id="R02",
        guard="G1",
        module="orchestrator",
        suite="slice",
        function="_require_actor",
        kind="drop_if",
        match="ACTIVE",
        description="accept an actor whose durable row is not ACTIVE",
    ),
    Mutant(
        id="R03",
        guard="G1",
        module="orchestrator",
        suite="slice",
        function="_require_actor",
        kind="drop_if",
        match="actor.role != db_role",
        description="let a server-bound role disagree with the durable row",
    ),
    # ---------------------------------------------------------------- G2 / FS-1
    Mutant(
        id="R04",
        guard="G2",
        module="staging",
        suite="slice",
        function="_contained_candidate",
        kind="cmp_swap",
        match="NotEq",
        description="accept a candidate outside the configured root",
    ),
    Mutant(
        id="R05",
        guard="G2",
        module="staging",
        suite="slice",
        function="_assert_no_symlink_components",
        kind="drop_if",
        match="S_ISLNK",
        description="follow a symlink component inside the root",
    ),
    Mutant(
        id="R06",
        guard="G2",
        module="staging",
        suite="slice",
        function="stage_media_source",
        kind="drop_if",
        match="_identity(after)",
        description="stop comparing the descriptor before and after the copy",
    ),
    Mutant(
        id="R07",
        guard="G2",
        module="staging",
        suite="slice",
        function="_open_regular",
        kind="drop_if",
        match="st_size > max_bytes",
        description="skip the size budget on the opened descriptor",
        equivalent=True,
        why=(
            "the in-copy budget raises the same TOO_LARGE code for the same class "
            "of input after reading max_bytes + 1 bytes, so the open-time check "
            "changes when the refusal is produced, not whether it is; keeping it "
            "is still right, because it refuses without copying an oversize file"
        ),
    ),
    Mutant(
        id="R08",
        guard="G2",
        module="staging",
        suite="slice",
        function="stage_media_source",
        kind="drop_if",
        match="size > max_bytes",
        description="keep copying after the file grows past the budget",
    ),
    # ---------------------------------------------------------------- G3 / AF-1
    Mutant(
        id="R09",
        guard="G3",
        module="auth_first",
        suite="authorder",
        function="get_route_handler",
        kind="negate_if",
        match="BODY_METHODS",
        description="wrap the routes that do not read a body instead of the ones that do",
    ),
    Mutant(
        id="R10",
        guard="G3",
        module="auth_first",
        suite="authorder",
        function="_auth_first",
        kind="replace_stmt",
        match="require_studio_caller(request,",
        arg="pass",
        description="drop the credential check from the auth-first wrapper",
    ),
    # ---------------------------------------------------------------- G4 / LK-1
    Mutant(
        id="R11",
        guard="G4",
        module="trim_api",
        suite="leaks",
        function="*",
        kind="replace_stmt",
        match="safe_detail('INVALID_CLIP')",
        arg="raise HTTPException(status_code=400, detail=str(exc)) from exc",
        description="put the trim exception text back into the response body",
    ),
    Mutant(
        id="R12",
        guard="G4",
        module="l4_api",
        suite="leaks",
        function="*",
        kind="replace_stmt",
        match="safe_detail('REPLAY_ERROR')",
        arg="raise HTTPException(status_code=400, detail=str(exc)) from exc",
        description="put the replay exception text back into the response body",
    ),
    # ---------------------------------------------------------------- LK-1 / lease
    Mutant(
        id="R13",
        guard="LK-1",
        module="orchestrator",
        suite="slice",
        function="_claim_phase_one",
        kind="drop_if",
        match="expires_ns > now_ns",
        description="reclaim a lease that has not expired (a second worker runs the same render)",
    ),
    Mutant(
        id="R14",
        guard="LK-1",
        module="orchestrator",
        suite="slice",
        function="_seal_phase_three",
        kind="drop_if",
        match="cursor.rowcount != 1",
        description="seal the passport even though the epoch fence found no row to complete",
    ),
    Mutant(
        id="R15",
        guard="LK-1",
        module="orchestrator",
        suite="slice",
        function="_claim_phase_one",
        kind="replace_stmt",
        match="reclaimed_epoch = int(row['claim_epoch']) + 1",
        arg="reclaimed_epoch = int(row['claim_epoch'])",
        description="reclaim the lease without advancing the epoch",
    ),
    Mutant(
        id="R16",
        guard="LK-1",
        module="orchestrator",
        suite="slice",
        function="_require_ttl",
        kind="drop_if",
        match="CLAIM_TTL_MIN_S <=",
        description="accept any claim TTL, including one that expires while a render runs",
    ),
    # ------------------------------------------------------- X8 / X9 anchors
    Mutant(
        id="R17",
        guard="X8",
        module="orchestrator",
        suite="slice",
        function="_compute_request_sha256",
        kind="dict_drop",
        match="rational_source_out",
        description="drop the trim end from the request fingerprint",
    ),
    Mutant(
        id="R18",
        guard="X9",
        module="orchestrator",
        suite="slice",
        function="_encode_to_cas",
        kind="replace_stmt",
        match="self._fsync_directory(self._cas_dir)",
        arg="pass",
        description="publish the CAS rename without fsyncing the directory",
    ),
)


def _git(*args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=120
    )
    return completed.stdout


def _require_clean_targets() -> None:
    """Refuse to mutate bytes that differ from the commit."""
    targets = sorted({MODULES[mutant.module] for mutant in MUTANTS})
    dirty = [
        line for line in _git("status", "--porcelain", "--", *targets).splitlines() if line.strip()
    ]
    if dirty:
        print("HARNESS ERROR: mutation targets are not the committed bytes:")
        for line in dirty:
            print(f"  {line}")
        raise SystemExit(2)


def _run_suite(suite: str, timeout: float, copy: Path) -> tuple[int, str]:
    command = [
        sys.executable,
        "-m",
        "pytest",
        *SUITES[suite],
        "-x",
        "-q",
        "-p",
        "no:randomly",
        "-p",
        "no:cacheprovider",
        "--no-header",
        "-o",
        "addopts=",
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=copy,
            env=_copy_env(copy),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    tail = (completed.stdout + completed.stderr).strip().splitlines()[-3:]
    return completed.returncode, " | ".join(tail)


def _baselines(timeout: float, copy: Path) -> None:
    for suite in sorted({mutant.suite for mutant in MUTANTS}):
        code, summary = _run_suite(suite, timeout, copy)
        print(f"baseline {suite:10} exit={code}  {summary[:100]}")
        if code != 0:
            print(
                f"HARNESS ERROR: baseline suite {suite!r} is not green; "
                "no kill from it would be meaningful"
            )
            raise SystemExit(2)


def _purge_copy_caches(copy: Path) -> None:
    """Purge ``__pycache__`` under the sandbox copy (bytecode purge).

    ``PYTHONDONTWRITEBYTECODE=1`` already suppresses new bytecode in the
    subprocess, but a stale ``__pycache__`` copied in from the checkout would
    still be importable, so every mutant is followed by an explicit purge of
    the copy's caches, and the whole copy is purged again in ``finally``.
    """
    for base in (copy / "src", copy / "tests"):
        if base.exists():
            for cache in base.rglob("__pycache__"):
                shutil.rmtree(cache, ignore_errors=True)
    importlib.invalidate_caches()


def _extension_digests(copy: Path) -> dict[str, str]:
    """SHA-256 of every compiled extension under the sandbox copy's src."""
    digests: dict[str, str] = {}
    for suffix in ("*.so", "*.pyd"):
        for path in (copy / "src").rglob(suffix):
            digests[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", nargs="*", default=None, help="run only these mutant ids")
    parser.add_argument("--timeout", type=float, default=900.0, help="per-run timeout")
    parser.add_argument("--skip-baseline", action="store_true", help="trust a prior baseline run")
    args = parser.parse_args()

    selected = [m for m in MUTANTS if not args.only or m.id in set(args.only)]
    if not selected:
        print("no mutants selected")
        return 2
    _require_clean_targets()

    # The live tree is never mutated: copy the whole tree into a mktemp sandbox
    # and run every baseline and mutant against that copy.
    copy = _make_copy()
    print(f"sandbox copy: {copy}")
    try:
        if not args.skip_baseline:
            _baselines(args.timeout, copy)

        originals: dict[Path, bytes] = {}
        digests: dict[Path, str] = {}
        for relative in MODULES.values():
            path = copy / relative
            payload = path.read_bytes()
            originals[path] = payload
            digests[path] = hashlib.sha256(payload).hexdigest()
        extensions_before = _extension_digests(copy)

        results: list[tuple[Mutant, str, str]] = []
        started = time.monotonic()
        try:
            for mutant in selected:
                path = copy / MODULES[mutant.module]
                original = originals[path]
                try:
                    changed = apply_mutation(original.decode("utf-8"), mutant.as_mutation())
                except Exception as exc:  # noqa: BLE001 - a broken mutant is reported, not fatal
                    results.append((mutant, "INVALID", f"{type(exc).__name__}: {exc}"))
                    continue
                if changed.encode("utf-8") == original:
                    results.append((mutant, "INVALID", "mutation produced identical source"))
                    continue
                try:
                    path.write_text(changed, encoding="utf-8")
                    _purge_copy_caches(copy)
                    code, tail = _run_suite(mutant.suite, args.timeout, copy)
                    if code != 0:
                        status = "VALID_KILL"
                    elif mutant.equivalent:
                        status = "EQUIVALENT"
                    else:
                        status = "SURVIVED"
                    results.append((mutant, status, tail))
                finally:
                    path.write_bytes(original)
                    _purge_copy_caches(copy)
                    if hashlib.sha256(path.read_bytes()).hexdigest() != digests[path]:
                        raise SystemExit(f"restoration failed for {path}")
        finally:
            for path, payload in originals.items():
                if path.read_bytes() != payload:
                    path.write_bytes(payload)
            _purge_copy_caches(copy)

        if _extension_digests(copy) != extensions_before:
            print("C-extension digests changed during the campaign")
            return 3

        killed = sum(1 for _, status, _ in results if status == "VALID_KILL")
        survived = [m.id for m, status, _ in results if status == "SURVIVED"]
        equivalent = [m.id for m, status, _ in results if status == "EQUIVALENT"]
        invalid = [m.id for m, status, _ in results if status == "INVALID"]
        for mutant, status, detail in results:
            print(f"{mutant.id} {status:10} {mutant.guard} {mutant.description}  [{detail[:110]}]")
            if status == "EQUIVALENT":
                print(f"   why equivalent: {mutant.why}")
        elapsed = time.monotonic() - started
        print(
            f"\n{len(results)} mutants · {killed} VALID_KILL "
            f"({100.0 * killed / max(len(results), 1):.1f}%) · "
            f"survived={survived} · equivalent={equivalent} · invalid={invalid} · {elapsed:.1f}s"
        )
        return 0 if killed == len(results) else 1
    finally:
        # The sandbox copy is throwaway: remove it whether the campaign
        # completed, raised, or returned early.  The live tree is untouched.
        shutil.rmtree(copy, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
