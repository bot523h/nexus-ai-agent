"""Unit tests for the Studio Workbench v2 HTTP API (Wave 6).

Includes the AST lazy-import guard: ``studio_workbench_api.py`` must have
zero module-scope imports of ``creative.studio_workbench`` or
``memory.counterfactual_engine`` so minimal-dependency CI jobs never fail
during test collection.
"""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

TOKEN = "workbench-test-token"
DIGEST = hashlib.sha256(b"clip").hexdigest()


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    from nexus_ai_agent.config.settings import get_settings

    get_settings.cache_clear()
    from nexus_ai_agent.api.studio_workbench_api import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _clip_payload(clip_id: str = "c1", start: str = "0", duration: str = "2") -> dict[str, str]:
    return {
        "clip_id": clip_id,
        "asset_id": f"asset-{clip_id}",
        "track_kind": "video",
        "source_start": "0",
        "source_duration": duration,
        "timeline_start": start,
        "audio_offset": "0",
        "fade_in": "0",
        "fade_out": "0",
        "crossfade_law": "linear_amplitude",
        "sha256_digest": DIGEST,
    }


class TestLazyImportGuard:
    def test_no_module_scope_heavy_imports(self) -> None:
        path = (
            Path(__file__).resolve().parents[2]
            / "src"
            / "nexus_ai_agent"
            / "api"
            / "studio_workbench_api.py"
        )
        tree = ast.parse(path.read_text(encoding="utf-8"))
        forbidden = ("creative.studio_workbench", "memory.counterfactual_engine")
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not any(bad in alias.name for bad in forbidden), alias.name
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not any(bad in node.module for bad in forbidden), node.module


class TestWorkbenchApi:
    def test_status_requires_auth(self, client: TestClient) -> None:
        assert client.get("/api/studio/v2/workbench/status").status_code == 401

    def test_status(self, client: TestClient) -> None:
        response = client.get(
            "/api/studio/v2/workbench/status", headers={"Authorization": f"Bearer {TOKEN}"}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert len(body["engines"]) == 5

    def test_compile_timeline(self, client: TestClient) -> None:
        response = client.post(
            "/api/studio/v2/workbench/compile-timeline",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={"clips": [_clip_payload()]},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["clip_count"] == 1
        assert body["is_valid"] is True
        assert len(body["digest"]) == 64

    def test_execute_vertical_slice(self, client: TestClient) -> None:
        response = client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={
                "project_id": "proj-1",
                "idempotency_key": "key-1",
                "plan": {"steps": 3},
                "clips": [_clip_payload()],
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["decision"] == "accept"
        assert body["is_valid"] is True

    def test_causal_counterfactual(self, client: TestClient) -> None:
        response = client.post(
            "/api/studio/v2/workbench/causal-counterfactual",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={
                "nodes": ["X", "Y"],
                "edges": [["X", "Y"]],
                "coefficients": {"Y": {"X": 2.0}},
                "noise_variances": {"X": 1.0, "Y": 1.0},
                "evidence": {"X": 1.0, "Y": 2.0},
                "intervention": {"X": 3.0},
                "outcome": "Y",
                "n_samples": 100,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["verdict"] == "estimated"
        assert body["mu_y"] == pytest.approx(7.0)

    def test_causal_counterfactual_abstain(self, client: TestClient) -> None:
        response = client.post(
            "/api/studio/v2/workbench/causal-counterfactual",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={
                "nodes": ["X", "Y"],
                "edges": [["X", "Y"]],
                "coefficients": {"Y": {"X": 2.0}},
                "noise_variances": {"X": 1.0, "Y": 1.0},
                "evidence": {"X": 1.0},
                "intervention": {"X": 3.0},
                "outcome": "Y",
                "n_samples": 5,
            },
        )
        assert response.status_code == 200
        assert response.json()["verdict"] == "abstain_insufficient_evidence"
