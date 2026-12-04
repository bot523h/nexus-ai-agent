"""Falsifiable contract of the Wave 7 mutation oracle.

The oracle is ``scripts/run_wave7_dr_and_catalog_mutations.py``.  A mutant is
``VALID_KILL`` only when its unmodified baseline is green, the mutation was
applied to the intended source file, the targeted tests fail for a semantic
reason, and the source is restored byte-for-byte.  A retry may follow only an
explicitly classified infrastructure verdict and can never convert a semantic
reading (``SURVIVED``, a red baseline, a usage error) into a kill.

These tests pin that contract by driving the oracle with scripted pytest
outcomes against a synthetic module, so no real source is mutated here.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
from collections import deque
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
KILL_OUTPUT = "FAILED tests/unit/test_synthetic.py::test_f - AssertionError: assert 1 == 2\n"


def _load() -> ModuleType:
    path = REPO / "scripts" / "run_wave7_dr_and_catalog_mutations.py"
    spec = importlib.util.spec_from_file_location("wave7_campaign_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def campaign() -> Iterator[ModuleType]:
    yield _load()


def _outcome(
    campaign: ModuleType, code: int | None, out: str = ""
) -> subprocess.CompletedProcess[str] | None:
    """A scripted pytest outcome: ``None`` is the oracle's own wall-clock timeout."""
    if code is None:
        return None
    return subprocess.CompletedProcess(
        args=[campaign.PYTEST[0]], returncode=code, stdout=out, stderr=""
    )


def _script(
    campaign: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    readings: Sequence[subprocess.CompletedProcess[str] | None],
) -> list[Sequence[str]]:
    """Replace the oracle's pytest call with ``readings``; return the calls made."""
    calls: list[Sequence[str]] = []
    remaining: deque[subprocess.CompletedProcess[str] | None] = deque(readings)

    def fake_run(tests: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
        calls.append(tests)
        return remaining.popleft()

    monkeypatch.setattr(campaign, "_run", fake_run)
    return calls


def _synthetic_mutant(campaign: ModuleType, directory: str) -> Any:
    """A well-formed mutant of a throwaway module (anchor appears exactly once)."""
    module = Path(directory) / "synthetic_kernel.py"
    module.write_text("def f(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    return campaign.Mutant(
        "T01", module, "x + 1", "x - 1", ("tests/unit/test_synthetic.py::test_f",), "f adds one"
    )


# --------------------------------------------------------------------------- #
# Verdict classification
# --------------------------------------------------------------------------- #
def test_infra_verdicts_are_exactly_the_classified_infrastructure_failures(
    campaign: ModuleType,
) -> None:
    assert campaign._INFRA_VERDICTS == frozenset(
        {"TIMEOUT", "INVALID_INFRA", "INVALID_EXIT_2", "INVALID_EXIT_3"}
    )
    for semantic in (
        "SURVIVED",
        "VALID_KILL",
        "INVALID_EXIT_4",
        "INVALID_EXIT_5",
        "INVALID_NO_FAILED_LINE",
        "INVALID_EXIT_-9",
    ):
        assert semantic not in campaign._INFRA_VERDICTS


@pytest.mark.parametrize(
    ("code", "out", "expected"),
    [
        (None, "", "TIMEOUT"),
        (0, "", "SURVIVED"),
        (1, KILL_OUTPUT, "VALID_KILL"),
        (1, "E   some error without a FAILED line\n", "INVALID_NO_FAILED_LINE"),
        (1, "=== ERRORS ===\nERROR collecting tests/unit/test_x.py\n", "INVALID_INFRA"),
        (1, KILL_OUTPUT + "SyntaxError: invalid syntax\n", "INVALID_INFRA"),
        (1, "collected 0 items\nno tests ran\n", "INVALID_INFRA"),
        (2, "", "INVALID_EXIT_2"),
        (3, "", "INVALID_EXIT_3"),
        (4, "ERROR: not found: tests/x.py::t\n", "INVALID_EXIT_4"),
        (5, "collected 0 items\n", "INVALID_EXIT_5"),
        (-9, "", "INVALID_EXIT_-9"),
    ],
)
def test_verdict_requires_a_real_failed_test_line_for_a_kill(
    campaign: ModuleType, code: int | None, out: str, expected: str
) -> None:
    assert campaign._verdict(_outcome(campaign, code, out)) == expected


# --------------------------------------------------------------------------- #
# Retry policy
# --------------------------------------------------------------------------- #
def test_a_survivor_is_final_and_never_retried(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The second reading would have killed the mutant; it must never be taken.
    calls = _script(
        campaign, monkeypatch, [_outcome(campaign, 0), _outcome(campaign, 1, KILL_OUTPUT)]
    )
    judgement = campaign._judge(("t",), accept="VALID_KILL")
    assert (judgement.verdict, judgement.first_verdict, judgement.retried) == (
        "SURVIVED",
        "SURVIVED",
        False,
    )
    assert judgement.provenance == "first attempt"
    assert len(calls) == 1


def test_a_red_baseline_is_final_and_never_retried(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _script(
        campaign, monkeypatch, [_outcome(campaign, 1, KILL_OUTPUT), _outcome(campaign, 0)]
    )
    judgement = campaign._judge(("t",), accept="SURVIVED")
    assert (judgement.verdict, judgement.retried) == ("VALID_KILL", False)
    assert len(calls) == 1


@pytest.mark.parametrize("code", [4, 5, 1])
def test_usage_collection_and_unlined_failures_are_semantic_and_never_retried(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    calls = _script(
        campaign, monkeypatch, [_outcome(campaign, code, "x"), _outcome(campaign, 1, KILL_OUTPUT)]
    )
    judgement = campaign._judge(("t",), accept="VALID_KILL")
    assert judgement.verdict != "VALID_KILL"
    assert judgement.retried is False
    assert len(calls) == 1


@pytest.mark.parametrize("first_code", [None, 2, 3])
def test_an_infra_reading_earns_exactly_one_retry_and_the_second_reading_is_final(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch, first_code: int | None
) -> None:
    calls = _script(
        campaign, monkeypatch, [_outcome(campaign, first_code), _outcome(campaign, 1, KILL_OUTPUT)]
    )
    judgement = campaign._judge(("t",), accept="VALID_KILL")
    assert judgement.verdict == "VALID_KILL"
    assert judgement.retried is True
    assert judgement.first_verdict != "VALID_KILL"
    assert judgement.provenance == f"retry after infra verdict {judgement.first_verdict}"
    assert len(calls) == 2


def test_two_infra_readings_are_final_and_never_earn_a_third(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _script(campaign, monkeypatch, [None, None, _outcome(campaign, 1, KILL_OUTPUT)])
    judgement = campaign._judge(("t",), accept="VALID_KILL")
    assert (judgement.verdict, judgement.retried) == ("TIMEOUT", True)
    assert len(calls) == 2


def test_an_infra_retry_cannot_rescue_a_survivor(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _script(
        campaign, monkeypatch, [None, _outcome(campaign, 0), _outcome(campaign, 1, KILL_OUTPUT)]
    )
    judgement = campaign._judge(("t",), accept="VALID_KILL")
    assert (judgement.verdict, judgement.retried) == ("SURVIVED", True)
    assert len(calls) == 2


# --------------------------------------------------------------------------- #
# Import root preflight
# --------------------------------------------------------------------------- #
def test_import_root_probe_accepts_this_tree(campaign: ModuleType) -> None:
    assert campaign._import_root_problem() is None


def test_import_root_probe_fails_closed_when_this_tree_is_not_the_import_root(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Path(tempfile.mkdtemp(prefix="wave7-oracle-root-"))
    try:
        monkeypatch.setattr(campaign, "REPO", other)
        problem = campaign._import_root_problem()
        assert problem is not None
        assert "resolved to" in problem
    finally:
        shutil.rmtree(other, ignore_errors=True)


# --------------------------------------------------------------------------- #
# End-to-end run() on a synthetic module
# --------------------------------------------------------------------------- #
def _run_synthetic(
    campaign: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    readings: Sequence[subprocess.CompletedProcess[str] | None],
    on_disk: list[str] | None = None,
) -> tuple[Any, list[Sequence[str]], str]:
    directory = tempfile.mkdtemp(prefix="wave7-oracle-")
    try:
        mutant = _synthetic_mutant(campaign, directory)
        original = mutant.module.read_bytes()
        calls: list[Sequence[str]] = []
        remaining: deque[subprocess.CompletedProcess[str] | None] = deque(readings)

        def fake_run(tests: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
            calls.append(tests)
            if on_disk is not None:
                on_disk.append(mutant.module.read_text(encoding="utf-8"))
            return remaining.popleft()

        monkeypatch.setattr(campaign, "_run", fake_run)
        result = campaign.run((mutant,), verbose=False)
        assert mutant.module.read_bytes() == original, "source must be restored byte-identically"
        return result, calls, original.decode("utf-8")
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_run_scores_a_kill_only_after_a_green_baseline_and_byte_identical_restore(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_disk: list[str] = []
    result, calls, original = _run_synthetic(
        campaign,
        monkeypatch,
        [_outcome(campaign, 0), _outcome(campaign, 1, KILL_OUTPUT), _outcome(campaign, 0)],
        on_disk,
    )
    killed, failures, stats = result
    assert (killed, failures) == (1, [])
    assert stats == {"first_attempt_kills": 1, "infra_retry_kills": 0, "infra_retries": 0}
    assert len(calls) == 3  # baseline, mutant, restored
    # The mutation was on disk exactly while the mutant was judged, and only then.
    assert on_disk == [original, original.replace("x + 1", "x - 1"), original]


def test_run_reports_a_survivor_with_its_first_attempt_and_never_retries_it(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, calls, _ = _run_synthetic(
        campaign,
        monkeypatch,
        [_outcome(campaign, 0), _outcome(campaign, 0), _outcome(campaign, 1, KILL_OUTPUT)],
    )
    killed, failures, stats = result
    assert killed == 0
    assert failures == [
        "T01: SURVIVED — property NOT caught (first attempt: SURVIVED; first attempt)"
    ]
    assert stats == {"first_attempt_kills": 0, "infra_retry_kills": 0, "infra_retries": 0}
    assert len(calls) == 2  # baseline, mutant — no retry, no restored phase


def test_run_rejects_a_mutant_whose_baseline_is_red(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, calls, _ = _run_synthetic(
        campaign, monkeypatch, [_outcome(campaign, 1, KILL_OUTPUT), _outcome(campaign, 0)]
    )
    killed, failures, _ = result
    assert killed == 0
    assert failures == [
        "T01: baseline not GREEN (VALID_KILL; first attempt) — mutant is not meaningful"
    ]
    assert len(calls) == 1


def test_run_keeps_an_infra_retry_apart_from_first_attempt_kills(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, calls, _ = _run_synthetic(
        campaign,
        monkeypatch,
        [_outcome(campaign, 0), None, _outcome(campaign, 1, KILL_OUTPUT), _outcome(campaign, 0)],
    )
    killed, failures, stats = result
    assert (killed, failures) == (1, [])
    assert stats == {"first_attempt_kills": 0, "infra_retry_kills": 1, "infra_retries": 1}
    assert len(calls) == 4


def test_run_rejects_a_mutant_whose_mutation_never_reaches_the_disk(
    campaign: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The verdicts look perfect, but the source never changed: not a kill.
    directory = tempfile.mkdtemp(prefix="wave7-oracle-")
    try:
        mutant = _synthetic_mutant(campaign, directory)
        original = mutant.module.read_bytes()

        def write_nothing(
            self: Path,
            data: str,
            encoding: str | None = None,
            errors: str | None = None,
            newline: str | None = None,
        ) -> int:
            assert self == mutant.module
            return len(data)  # pretend to write, change nothing on disk

        monkeypatch.setattr(Path, "write_text", write_nothing)
        _script(campaign, monkeypatch, [_outcome(campaign, 0), _outcome(campaign, 1, KILL_OUTPUT)])
        killed, failures, _ = campaign.run((mutant,), verbose=False)
        assert killed == 0
        assert failures == ["T01: mutation NOT applied to the intended source file"]
        assert mutant.module.read_bytes() == original
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_every_declared_mutant_targets_the_intended_wave7_source_files(
    campaign: ModuleType,
) -> None:
    mutants = campaign.MUTANTS
    assert len(mutants) == 70
    allowed = {
        "fenced_lease_consensus.py",
        "chandy_lamport_snapshot.py",
        "remote_cas_dr_verifier.py",
        "portrait_pipeline_executor.py",
        "scene_pipeline_executor.py",
        "omega_atlas_unified_dispatcher.py",
        "pwa_offline_range_conformance.py",
        "_real_bytes.py",
    }
    for mutant in mutants:
        assert mutant.module.parent.name in {
            "multihost_fencing_and_dr",
            "catalog_runtime_closure",
        }, mutant.mutant_id
        assert mutant.module.name in allowed, mutant.mutant_id
        assert mutant.module.is_file(), mutant.module
        assert campaign.validate(mutant) is None, mutant.mutant_id
