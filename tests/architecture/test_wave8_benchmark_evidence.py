"""EV-1: the Wave 8 benchmark artifacts must be honest, head-bound evidence.

Defect **EV-1** (remediation v3.13.0).  ``scripts/benchmark_wave8_l4_and_allen.py``

* recorded ``head_sha`` as ``<sha>-dirty`` whenever the worktree was dirty — a
  string that names no commit, so the artifact could not be bound to a revision;
* carried no ``source_revision`` at all, unlike the Wave 9 runner, which had
  already been hardened;
* labelled its rows with no execution tier and its report with no truth
  statement, so a reader had to infer that the numbers are a single-host
  deterministic replay rather than a production or multi-region measurement;
* wrote the artifact without validating any of the above.

The runner now mirrors the Wave 9 contract: a bare 40-hex ``source_revision``,
``git.dirty`` false, one execution tier per row, an explicit
``truth = {production: false, l4: false}``, and refusal (exit 2) on a dirty
worktree.  Every committed artifact carries the same fields; the rebinding is
declared as *provenance only* — those numbers were not re-measured.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Final

import pytest

ROOT: Final[Path] = Path(__file__).resolve().parents[2]
SCRIPT: Final[Path] = ROOT / "scripts" / "benchmark_wave8_l4_and_allen.py"
ARTIFACT_DIR: Final[Path] = ROOT / "docs" / "benchmarks"
REVISION: Final[str] = "0123456789abcdef0123456789abcdef01234567"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("benchmark_wave8_l4_and_allen_ev1", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def runner() -> ModuleType:
    return _load_script()


def subproz_ok(argv: list[str]) -> bool:
    """Whether *argv* exits 0 -- a plain check, not a skip."""
    return subprocess.run(argv, cwd=ROOT, capture_output=True, text=True).returncode == 0


def _artifacts() -> list[Path]:
    found = sorted(ARTIFACT_DIR.glob("wave8_l4_and_allen_*.json"))
    assert found, "no committed wave8 artifacts"
    return found


def _valid_report(runner: ModuleType) -> dict[str, Any]:
    return {
        "schema": runner.REPORT_SCHEMA,
        "source_revision": REVISION,
        "head_sha": REVISION,
        "git": {"head_sha": REVISION, "short": REVISION[:12], "dirty": False},
        "truth": {"execution_scope": "single host", "production": False, "l4": False},
        "execution_tier": runner.EXECUTION_TIER,
        "workloads": {
            "w1": {"execution_tier": runner.EXECUTION_TIER, "ok": True, "n": 3.0},
        },
    }


def test_a_clean_report_validates(runner: ModuleType) -> None:
    assert runner.validate_artifact(_valid_report(runner), REVISION) == []


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda r: r.update(source_revision=f"{REVISION}-dirty"), "is dirty"),
        (lambda r: r.update(source_revision=""), "not a bare 40-hex revision"),
        (lambda r: r["git"].update(dirty=True), "git.dirty is not False"),
        (lambda r: r["truth"].update(production=True), "truth.production is not False"),
        (lambda r: r["truth"].update(l4=True), "truth.l4 is not False"),
        (lambda r: r["workloads"]["w1"].pop("execution_tier"), "execution_tier"),
        (lambda r: r.update(workloads={}), "no workload rows"),
    ],
)
def test_each_defect_is_rejected(runner: ModuleType, mutate: Any, expected: str) -> None:
    report = _valid_report(runner)
    mutate(report)
    problems = runner.validate_artifact(report)
    assert any(expected in problem for problem in problems), problems


def test_the_revision_never_carries_a_dirty_suffix(runner: ModuleType) -> None:
    """``_git_state`` returns the bare revision plus a separate dirty flag."""
    import inspect

    source = inspect.getsource(runner._git_state)
    assert "-dirty" not in source.split('"""')[-1], source
    sha, dirty = runner._git_state()
    assert runner.REVISION_RE.fullmatch(sha), sha
    assert isinstance(dirty, bool)


def test_the_runner_refuses_a_dirty_worktree_before_measuring(
    runner: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "_git_state", lambda: (REVISION, True))
    called: list[int] = []
    monkeypatch.setattr(runner, "run_benchmark", lambda **kwargs: called.append(1) or {})
    assert runner.main(["--trials", "3", "--out", str(tmp_path)]) == 2
    assert called == [], "a dirty worktree must be refused before any measurement"
    assert list(tmp_path.iterdir()) == [], "no artifact may be written"


@pytest.mark.parametrize("path", _artifacts(), ids=lambda path: path.name)
def test_every_committed_artifact_is_head_bound_evidence(runner: ModuleType, path: Path) -> None:
    report = json.loads(path.read_text(encoding="utf-8"))
    assert runner.validate_artifact(report) == []
    revision = report["source_revision"]
    assert runner.REVISION_RE.fullmatch(revision)
    # The artifact names one revision and its own git block agrees with it.  The
    # commit itself cannot be resolved in a shallow checkout, so existence is
    # asserted only where the object is present — never assumed.
    assert report["git"]["head_sha"] == revision
    assert report["git"]["dirty"] is False
    assert report["git"]["short"] == revision[:12]
    present = subproz_ok(["git", "cat-file", "-e", f"{revision}^{{commit}}"])
    if present:
        assert subproz_ok(["git", "merge-base", "--is-ancestor", revision, "HEAD"]), (
            f"{revision} is not an ancestor of HEAD"
        )
    companion = path.with_suffix(".md")
    assert companion.is_file(), companion
    markdown = companion.read_text(encoding="utf-8")
    assert revision in markdown
    assert "production=`False`" in markdown
    assert "L4=`False`" in markdown


def test_no_artifact_claims_production_or_l4(runner: ModuleType) -> None:
    for path in _artifacts():
        body = path.read_text(encoding="utf-8")
        assert '"production": true' not in body, path.name
        assert '"l4": true' not in body, path.name
