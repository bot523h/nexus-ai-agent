"""BK-1 (issue #85) and CI-1: the workflow files must not lie.

Defect **BK-1** — on the ``3c7c8547`` baseline the ``backup-db`` job in
``.github/workflows/maintenance.yml`` finished **green while no backup ran**:
with no ``NEXUS_DATABASE_URL`` it ran the CI-local SQLite self-test, and there
was no step recording that the production backup it is named after never
happened.  A green nightly backup job that executes no backup is worse than a
red one.

Defect **CI-1** — ``test`` and ``python-parity`` in ``.github/workflows/ci.yml``
carried ``timeout-minutes: 75`` and were cancelled at the cap on ``main`` with
zero failing tests.

These tests read the shipped workflow files as data.  They do not run GitHub
Actions; what they prove is that the declaration is honest.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MAINTENANCE = REPO_ROOT / ".github" / "workflows" / "maintenance.yml"
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"

BACKUP_NOT_EXECUTED = (
    "BACKUP NOT EXECUTED: NEXUS_DATABASE_URL is not configured; only a local SQLite self-test ran."
)


@functools.lru_cache(maxsize=4)
def _load(path: Path) -> dict[str, Any]:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _backup_job() -> dict[str, Any]:
    return _load(MAINTENANCE)["jobs"]["backup-db"]


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return list(job.get("steps") or [])


def _step_run_text(step: dict[str, Any]) -> str:
    return str(step.get("run") or "")


def test_the_backup_job_still_exists_and_is_still_the_nightly_one() -> None:
    job = _backup_job()
    condition = str(job.get("if") or "")
    assert "workflow_dispatch" in condition
    assert "17 3 * * *" in condition


def _honesty_text() -> str:
    """The one step that runs the CI branch and states the backup did not happen."""
    steps = _steps(_backup_job())
    matching = [
        _step_run_text(step) for step in steps if BACKUP_NOT_EXECUTED in _step_run_text(step)
    ]
    assert len(matching) == 1, [step.get("name") for step in steps]
    return matching[0]


def test_a_job_with_no_production_dsn_says_no_backup_ran() -> None:
    """The literal sentence the operator reads must exist in the CI branch."""
    text = _honesty_text()
    assert "GITHUB_STEP_SUMMARY" in text, "the sentence must reach the job summary"
    assert "mode=ci" in text, "it must live in the branch that runs without a DSN"
    assert "NEXUS_DATABASE_URL" in text


def test_the_no_backup_statement_precedes_the_production_backup_step() -> None:
    steps = _steps(_backup_job())
    names = [str(step.get("name") or "") for step in steps]
    honesty = next(
        index for index, step in enumerate(steps) if BACKUP_NOT_EXECUTED in _step_run_text(step)
    )
    self_test = next(index for index, name in enumerate(names) if name.startswith("CI self-test"))
    nightly = next(
        index for index, name in enumerate(names) if name.startswith("Nightly DB backup")
    )
    assert honesty < self_test < nightly, (honesty, self_test, nightly)


def test_the_owner_can_turn_a_missing_backup_into_a_red_job() -> None:
    """``NEXUS_REQUIRE_PROD_BACKUP=true`` must fail the job, not warn."""
    steps = _steps(_backup_job())
    honesty = next(step for step in steps if BACKUP_NOT_EXECUTED in _step_run_text(step))
    text = _step_run_text(honesty)
    job_env = str(_backup_job().get("env") or {})
    assert "NEXUS_REQUIRE_PROD_BACKUP" in job_env, job_env
    assert re.search(r'if \[ "\$\{NEXUS_REQUIRE_PROD_BACKUP:-\}" = "true" \]', text)
    assert re.search(r"^\s*exit 1\s*$", text, re.MULTILINE)
    assert "::error" in text


def test_the_production_backup_step_is_unchanged_and_still_gated_on_production() -> None:
    steps = _steps(_backup_job())
    nightly = next(
        step for step in steps if str(step.get("name") or "").startswith("Nightly DB backup")
    )
    assert "steps.mode.outputs.mode == 'production'" in str(nightly.get("if") or "")
    assert "nexus maintenance backup" in _step_run_text(nightly)


@pytest.mark.parametrize("job_name", ["test", "python-parity"])
def test_the_heavy_jobs_are_not_capped_at_seventy_five_minutes(job_name: str) -> None:
    job = _load(CI)["jobs"][job_name]
    cap = int(job["timeout-minutes"])
    assert cap >= 110, (job_name, cap)
    # CI-1 is a raise, never a lowering: the floor is the value that was too low.
    assert cap > 75, (job_name, cap)


def test_every_other_ci_timeout_is_unchanged_and_no_job_is_unbounded() -> None:
    jobs = _load(CI)["jobs"]
    for name, job in jobs.items():
        assert "timeout-minutes" in job, f"{name} has no timeout cap"
        assert int(job["timeout-minutes"]) > 0, name
    assert int(jobs["lint"]["timeout-minutes"]) == 20
    assert int(jobs["extras-matrix"]["timeout-minutes"]) == 25


def test_the_raise_is_documented_at_both_sites() -> None:
    text = CI.read_text(encoding="utf-8")
    assert text.count("CI-1") >= 2, "both raised sites must say why"
    assert "timeout-minutes: 75" not in text
