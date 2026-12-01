"""The NEF golden pipeline as a queued job: reachable, lazy, and fail-closed."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from nexus_ai_agent.adapters.in_process_job_queue import default_artifact_verifiers
from nexus_ai_agent.creative.federation import self_check, worker_adapter
from nexus_ai_agent.creative.federation.registry_and_portfolio import (
    NagarEngineFederationRegistry,
)
from nexus_ai_agent.creative.federation.worker_adapter import (
    FEDERATION_GOLDEN_PIPELINE_JOB_TYPE,
    FEDERATION_INVALID_PAYLOAD,
    FEDERATION_VERDICT_FAILED,
    REASON_FEDERATION_DIGEST,
    REASON_FEDERATION_VERDICT,
    federation_golden_pipeline_job,
    federation_golden_pipeline_verifier,
)
from nexus_ai_agent.jobs.verification import REASON_NO_CLAIM
from nexus_ai_agent.worker import default_job_handlers


def test_worker_registers_the_pipeline_and_its_independent_verifier() -> None:
    assert (
        default_job_handlers()[FEDERATION_GOLDEN_PIPELINE_JOB_TYPE]
        is federation_golden_pipeline_job
    )
    assert (
        default_artifact_verifiers()[FEDERATION_GOLDEN_PIPELINE_JOB_TYPE]
        is federation_golden_pipeline_verifier
    )


def test_module_level_imports_stay_light() -> None:
    """The federation stack is imported inside the handler, never at module load."""
    source = Path(worker_adapter.__file__).read_text(encoding="utf-8")
    module_level: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, ast.ImportFrom) and node.module:
            module_level.add(node.module)
        elif isinstance(node, ast.Import):
            module_level.update(alias.name for alias in node.names)
    assert not {name for name in module_level if "federation.self_check" in name}
    assert "run_federation_self_check" in source  # the handler body owns it


async def test_handler_runs_the_golden_pipeline_and_the_verifier_accepts(
    tmp_path: Path,
) -> None:
    result = await federation_golden_pipeline_job({"workspace_root": str(tmp_path / "ws")})

    assert result["success"] is True
    assert result["verdict"] == "PASS"
    assert str(result["dag_digest"]).startswith("sha256:")
    assert str(result["passport_digest"]).startswith("sha256:")
    assert result["engine_count"] == 15
    assert result["operation_count"] == 15
    assert result["checks"]

    outcome = federation_golden_pipeline_verifier({"project_id": "p1"}, result)
    assert outcome.ok, outcome.reason_code
    assert outcome.summary["verdict"] == "PASS"
    assert outcome.summary["dag_digest"] == result["dag_digest"]


async def test_a_blocked_self_check_becomes_a_typed_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty registry blocks the pipeline; the job reports it, never pretends."""
    monkeypatch.setattr(self_check, "default_registry", NagarEngineFederationRegistry)
    result = await federation_golden_pipeline_job({})

    assert result["success"] is False
    assert result["error_code"] == FEDERATION_VERDICT_FAILED
    assert result["verdict"] == "BLOCKED"
    outcome = federation_golden_pipeline_verifier({}, result)
    assert not outcome.ok
    assert outcome.reason_code == REASON_FEDERATION_VERDICT


async def test_invalid_payload_is_a_typed_failure_not_a_crash() -> None:
    for payload in (
        {"workspace_root": 7},
        {"keep_workspace": "yes"},
    ):
        result = await federation_golden_pipeline_job(payload)
        assert result["success"] is False
        assert result["error_code"] == FEDERATION_INVALID_PAYLOAD


def test_verifier_refuses_a_failed_verdict() -> None:
    outcome = federation_golden_pipeline_verifier(
        {},
        {
            "success": False,
            "error_code": FEDERATION_VERDICT_FAILED,
            "verdict": "BLOCKED",
            "dag_digest": "",
            "passport_digest": "",
        },
    )
    assert not outcome.ok
    assert outcome.reason_code == REASON_FEDERATION_VERDICT


def test_verifier_refuses_malformed_digests_counts_and_checks() -> None:
    good = {
        "verdict": "PASS",
        "dag_digest": "sha256:" + "a" * 64,
        "passport_digest": "sha256:" + "b" * 64,
        "engine_count": 15,
        "operation_count": 15,
        "checks": ["registry:engines=15:operations=15"],
    }
    assert federation_golden_pipeline_verifier({}, dict(good)).ok

    for override, reason in (
        ({"dag_digest": "a" * 64}, REASON_FEDERATION_DIGEST),
        ({"passport_digest": "sha256:xyz"}, REASON_FEDERATION_DIGEST),
        ({"engine_count": 0}, REASON_FEDERATION_DIGEST),
        ({"operation_count": True}, REASON_FEDERATION_DIGEST),
        ({"checks": ()}, REASON_NO_CLAIM),
    ):
        outcome = federation_golden_pipeline_verifier({}, {**good, **override})
        assert not outcome.ok, override
        assert outcome.reason_code == reason, override


def test_verifier_refuses_a_non_mapping_result() -> None:
    outcome = federation_golden_pipeline_verifier({}, "not-a-result")  # type: ignore[arg-type]
    assert not outcome.ok
    assert outcome.reason_code == REASON_NO_CLAIM
