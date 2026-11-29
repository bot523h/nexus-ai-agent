"""The federation must be reachable from production, not only from tests.

Two surfaces are pinned here: ``python -m nexus_ai_agent.nagar --federation``
(``--verify-federation`` is the accepted alias)
and the Studio HTTP routes. Both call the same ``self_check`` code, so a regression
in either one is a regression in the other.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from nexus_ai_agent.creative.federation import self_check as self_check_module
from nexus_ai_agent.creative.federation.self_check import (
    FederationSelfCheckReport,
    run_federation_self_check,
)
from nexus_ai_agent.nagar import __main__ as nagar_main

TOKEN = "dashboard-secret-0123456789"


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()
    from nexus_ai_agent.api import app as app_module

    yield TestClient(app_module.app, base_url="https://testserver")
    settings_module.get_settings.cache_clear()


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def test_self_check_seals_a_verified_artifact_on_a_throwaway_workspace(
    tmp_path: object,
) -> None:
    report = run_federation_self_check()
    assert report.ok is True
    assert report.verdict == "PASS"
    assert report.engine_count >= 8
    assert report.operation_count >= 8
    assert report.dag_digest.startswith("sha256:")
    assert report.passport_digest.startswith("sha256:")
    assert any(
        check.startswith("pipeline:NAGAR-GOLDEN-MEDIA-PIPELINE-V1") for check in report.checks
    )
    assert json.dumps(report.to_jcs_dict())  # JSON-projectable for the API


def test_self_check_reports_blocked_when_the_registry_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nexus_ai_agent.creative.federation.registry_and_portfolio import (
        NagarEngineFederationRegistry,
    )

    monkeypatch.setattr(
        self_check_module, "default_registry", lambda: NagarEngineFederationRegistry()
    )
    report = run_federation_self_check()
    assert report.ok is False
    assert report.verdict == "BLOCKED"
    assert report.details["reason"] == "empty_registry"


def test_cli_verify_federation_exits_zero_and_prints_the_gate(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert nagar_main.main(["--verify-federation"]) == 0
    out = capsys.readouterr().out
    assert "FEDERATION GATE: GREEN" in out
    assert "VERIFIED_ARTIFACT sealed" in out


def test_cli_federation_flag_is_the_documented_spelling(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert nagar_main.main(["--federation"]) == 0
    out = capsys.readouterr().out
    assert "FEDERATION: verdict:PASS" in out
    assert "FEDERATION GATE: GREEN" in out


def test_cli_verify_federation_exits_non_zero_on_a_red_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    red = FederationSelfCheckReport(
        ok=False,
        verdict="BLOCKED",
        dag_digest="",
        passport_digest="",
        engine_count=0,
        operation_count=0,
        checks=("registry:engines=0:operations=0",),
    )
    monkeypatch.setattr(
        "nexus_ai_agent.creative.federation.self_check.run_federation_self_check",
        lambda: red,
    )
    assert nagar_main.main(["--verify-federation"]) == 1
    assert "FEDERATION GATE: RED" in capsys.readouterr().out


def test_the_api_pipeline_name_matches_the_pipeline_constant() -> None:
    from nexus_ai_agent.api import studio_federation
    from nexus_ai_agent.creative.federation.golden_pipelines import GOLDEN_MEDIA_PIPELINE_V1

    assert studio_federation.SUPPORTED_PIPELINES == (GOLDEN_MEDIA_PIPELINE_V1,)


def test_the_studio_router_does_not_import_the_federation_at_module_scope() -> None:
    """``studio_web`` is imported by every API test; its dependency set must stay small."""
    import ast
    import inspect

    from nexus_ai_agent.api import studio_federation

    tree = ast.parse(inspect.getsource(studio_federation))
    module_level = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    names = {
        alias.name
        for node in module_level
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    } | {
        alias.name for node in module_level if isinstance(node, ast.Import) for alias in node.names
    }
    assert not any("creative.federation" in name for name in names)


def test_studio_federation_status_requires_authentication(client: TestClient) -> None:
    response = client.get("/api/studio/v2/federation/status")
    assert response.status_code == 401


def test_studio_federation_status_reports_the_sealed_verdict(client: TestClient) -> None:
    response = client.get("/api/studio/v2/federation/status", headers=_auth())
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["verdict"] == "PASS"
    assert body["pipeline"] == "NAGAR-GOLDEN-MEDIA-PIPELINE-V1"
    assert body["passport_digest"].startswith("sha256:")
    assert response.headers["cache-control"] == "no-store"


def test_studio_golden_pipeline_requires_authentication(client: TestClient) -> None:
    response = client.post("/api/studio/v2/federation/execute-golden-pipeline", json={})
    assert response.status_code == 401


def test_studio_golden_pipeline_rejects_an_unknown_pipeline(client: TestClient) -> None:
    response = client.post(
        "/api/studio/v2/federation/execute-golden-pipeline",
        headers=_auth(),
        json={"pipeline": "SOMETHING-ELSE"},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "unsupported_pipeline"


@pytest.mark.parametrize(
    ("payload", "detail"),
    [
        ({"project_id": ""}, "invalid_project_id"),
        ({"base_revision_id": "x" * 129}, "invalid_base_revision_id"),
        ({"target_loudness_lufs": "loud"}, "invalid_target_loudness_lufs"),
        ({"target_loudness_lufs": 3.0}, "target_loudness_out_of_range"),
        ({"frame_count": 1}, "frame_count_out_of_range"),
        ({"frame_count": 3}, "frame_count_out_of_range"),
        ({"frame_count": 601}, "frame_count_out_of_range"),
        ({"frame_count": True}, "invalid_frame_count"),
    ],
)
def test_studio_golden_pipeline_validates_the_body(
    client: TestClient, payload: dict[str, object], detail: str
) -> None:
    response = client.post(
        "/api/studio/v2/federation/execute-golden-pipeline", headers=_auth(), json=payload
    )
    assert response.status_code == 400
    assert response.json()["detail"] == detail


def test_studio_golden_pipeline_rejects_a_cross_tenant_request(client: TestClient) -> None:
    response = client.post(
        "/api/studio/v2/federation/execute-golden-pipeline",
        headers={**_auth(), "x-nexus-tenant": "tenant-other"},
        json={"tenant_id": "tenant-nexus"},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "tenant_mismatch"


def test_studio_golden_pipeline_executes_and_seals(client: TestClient) -> None:
    response = client.post(
        "/api/studio/v2/federation/execute-golden-pipeline",
        headers=_auth(),
        json={"project_id": "project-return-protocol", "frame_count": 6},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["verdict"] == "PASS"
    assert body["pipeline"] == "NAGAR-GOLDEN-MEDIA-PIPELINE-V1"
    assert re.fullmatch(r"[0-9a-f]{40,64}", body["artifact_digest"])
    assert len(body["node_digests"]) >= 5
    assert body["signing_key_id"] == "nagar-self-check"
