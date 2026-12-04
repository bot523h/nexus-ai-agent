"""Anchor, isolation and disposition guards for the Stage 5 campaign.

The Stage 5 mutation campaign attacks the Workbench and Memory layers, and it
can fail silently in the same three ways the older campaigns did:

* **anchor drift** — a probe whose snippet no longer occurs (or occurs twice)
  mutates nothing, or mutates the wrong site;
* **shadowed imports** — CI runs in a detached worktree while the package is
  installed editable, so a campaign without the ``PYTHONPATH`` pin imports the
  *installed* copy and every mutant "survives";
* **disposition drift** — a campaign documented as evidence that no workflow
  step ever executes.

Each is a unit-test failure here rather than a mysterious green check later.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
CAMPAIGN = REPO / "scripts" / "run_stage5_workbench_memory_mutations.py"
BENCHMARK = REPO / "scripts" / "benchmark_stage5_workbench_memory.py"
REGISTRY = REPO / "docs" / "engineering" / "SCRIPT_DISPOSITION_REGISTRY.md"
CI = REPO / ".github" / "workflows" / "ci.yml"


@pytest.fixture(scope="module")
def campaign() -> dict[str, Any]:
    argv = sys.argv
    sys.argv = [str(CAMPAIGN)]
    try:
        return runpy_load(CAMPAIGN)
    finally:
        sys.argv = argv


def runpy_load(script: Path) -> dict[str, Any]:
    import runpy

    return runpy.run_path(str(script), run_name="stage5_harness_under_test")


def test_campaign_ships_one_hundred_and_one_mutants(
    campaign: dict[str, Any],
) -> None:
    assert len(campaign["MUTATIONS"]) == 101
    assert len(campaign["WORKBENCH_MUTANTS"]) == 40
    assert len(campaign["MEMORY_MUTANTS"]) == 35
    assert len(campaign["API_MUTANTS"]) == 26


def test_every_probe_has_one_unique_wellformed_id(campaign: dict[str, Any]) -> None:
    """101 probes, 101 distinct ids, 101 distinct mutation sites.

    The audit asked for explicit unique ids: a duplicated id hides one probe
    behind another, and two probes on one anchor mutate the same line twice and
    score the second one from an already-broken tree.
    """
    assert campaign["audit_mutant_ids"]() == []
    identifiers = [campaign["mutant_id"](mutation) for mutation in campaign["MUTATIONS"]]
    assert len(identifiers) == len(set(identifiers)) == 101
    assert sum(1 for name in identifiers if name.startswith("W")) == 40
    assert sum(1 for name in identifiers if name.startswith("M")) == 35
    assert sum(1 for name in identifiers if name.startswith("A")) == 26
    anchors = [(str(mutation.path), mutation.old) for mutation in campaign["MUTATIONS"]]
    assert len(set(anchors)) == 101


def test_ci_enforces_a_stage5_coverage_floor() -> None:
    """The audit's Task 3: the floor must be executed, not just documented."""
    workflow = yaml.safe_load(CI.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["test"]["steps"]
    step = next(
        s
        for s in steps
        if str(s.get("name", "")).startswith("Stage 5 workbench + memory coverage floor")
    )
    assert step["env"]["COVERAGE_FILE"] == "/tmp/.coverage.stage5_workbench_memory"
    assert "--cov-branch" in step["run"]
    assert "--cov-fail-under=99" in step["run"]
    for module in (
        "nexus_ai_agent.creative.studio_workbench.workbench_orchestrator",
        "nexus_ai_agent.memory",
        "nexus_ai_agent.api.studio_workbench_api",
        "nexus_ai_agent.api.studio_role_gateway",
    ):
        assert f"--cov={module}" in step["run"]
    # The role-gateway suite must be *executed* by the floor job, not merely
    # measured: a module listed with --cov but never driven reports 0%.
    assert "tests/unit/test_studio_role_gateway.py" in step["run"]
    # Sixteen modules: the memory *package* is requested so that
    # ``memory/__init__.py`` (the lazy PEP 562 export table) is measured, and the
    # three pre-Stage-5 0% modules are omitted by path instead of the floor
    # being lowered to accommodate them.
    assert "--cov-config=constraints/coverage-stage5.rc" in step["run"]
    rc = (REPO / "constraints" / "coverage-stage5.rc").read_text(encoding="utf-8")
    for legacy in ("memory/eval.py", "memory/long_term.py", "memory/riemannian_vector_fallback.py"):
        assert legacy in rc
    omitted = [line.strip() for line in rc.splitlines() if line.startswith("    ")]
    assert "memory/__init__.py" not in omitted
    assert len(omitted) == 3


def test_every_anchor_occurs_exactly_once_and_parses(campaign: dict[str, Any]) -> None:
    drift: dict[str, int] = {}
    for mutation in campaign["MUTATIONS"]:
        count = mutation.path.read_text(encoding="utf-8").count(mutation.old)
        if count != 1:
            drift[f"{mutation.name}:{mutation.path.name}"] = count
    assert drift == {}, f"stage 5 anchors must occur exactly once: {drift}"


def test_every_anchor_reports_the_line_it_starts_on(campaign: dict[str, Any]) -> None:
    """The evidence record cites 101 anchors by ``file:line``, not just by text."""
    for mutation in campaign["MUTATIONS"]:
        line = campaign["anchor_line"](mutation)
        source_lines = mutation.path.read_text(encoding="utf-8").splitlines()
        assert 1 <= line <= len(source_lines), mutation.name
        assert mutation.old.splitlines()[0] in source_lines[line - 1], mutation.name


def test_the_anchor_table_lists_all_one_hundred_and_one(
    campaign: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    campaign["print_anchor_table"]()
    rows = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line[:3].strip().isdigit() and "::" in line
    ]
    assert len(rows) == 101
    assert all(":" in row for row in rows)


def test_every_mutant_differs_from_its_anchor_and_still_parses(campaign: dict[str, Any]) -> None:
    for mutation in campaign["MUTATIONS"]:
        assert mutation.old != mutation.new, mutation.name
        text = mutation.path.read_text(encoding="utf-8")
        mutated = text.replace(mutation.old, mutation.new, 1)
        ast.parse(mutated)  # raises SyntaxError if the mutant is not valid Python


def test_every_mutant_names_an_existing_test_node(campaign: dict[str, Any]) -> None:
    for mutation in campaign["MUTATIONS"]:
        node = mutation.expected_node_ids[0]
        path, _, _rest = node.partition("::")
        assert (REPO / path).is_file(), f"{mutation.name}: {path} is not a test module"


def test_campaign_pins_pythonpath_to_the_tree_under_mutation(
    campaign: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    class _Done:
        returncode = 0

    def fake_run(cmd: list[str], **kwargs: Any) -> _Done:
        seen["cmd"] = cmd
        seen.update(kwargs)
        return _Done()

    monkeypatch.setattr(subprocess, "run", fake_run)
    campaign["_run_pytest"]((f"{campaign['SUITES'][0]}::TestX",))
    assert seen["env"]["PYTHONPATH"] == str(Path(campaign["ROOT"]) / "src")
    assert seen["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert Path(seen["cwd"]) == Path(campaign["ROOT"])
    assert "no:cacheprovider" not in seen["cmd"]  # no cache is used, nothing to shadow
    assert "-B" in seen["cmd"]


def test_campaign_rejects_infrastructure_failures(campaign: dict[str, Any]) -> None:
    class _Result:
        def __init__(self, returncode: int, stdout: str) -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = ""

    node = ("tests/unit/memory/test_causal_graph.py::TestCausalDAG",)
    assert campaign["_is_valid_kill"](_Result(2, "collection error"), node) == (
        False,
        "pytest exit code 2 (not 1)",
    )
    ok, reason = campaign["_is_valid_kill"](
        _Result(1, f"FAILED {node[0]}::test_x - AssertionError\n"), node
    )
    assert ok is True and reason == ""
    # A failure on an *unrelated* node is not a kill of this mutant.
    unrelated, _ = campaign["_is_valid_kill"](
        _Result(1, "FAILED tests/unit/other.py::test_y - AssertionError\n"), node
    )
    assert unrelated is False


def test_ci_runs_the_stage5_campaign_in_the_detached_worktree() -> None:
    workflow = yaml.safe_load(CI.read_text(encoding="utf-8"))
    job = workflow["jobs"]["execution-core-mutations"]
    assert job["timeout-minutes"] <= 30
    runs = [step.get("run", "") for step in job["steps"]]
    assert any("git worktree add --detach" in run for run in runs)
    step = next(
        s for s in job["steps"] if "run_stage5_workbench_memory_mutations.py" in s.get("run", "")
    )
    assert "mutation-worktree" in step["working-directory"]
    assert step.get("env", {}).get("PYTHONDONTWRITEBYTECODE") == "1"
    assert any("git diff --exit-code" in run for run in runs)


def test_registry_declares_both_stage5_scripts() -> None:
    registry = REGISTRY.read_text(encoding="utf-8")
    assert "run_stage5_workbench_memory_mutations.py" in registry
    assert "benchmark_stage5_workbench_memory.py" in registry
    assert "CI-executed" in registry


def test_benchmark_script_binds_numbers_to_a_commit() -> None:
    source = BENCHMARK.read_text(encoding="utf-8")
    assert '"rev-parse", "HEAD"' in source
    assert '"git_worktree_clean"' in source
    assert "trials_ms" in source
