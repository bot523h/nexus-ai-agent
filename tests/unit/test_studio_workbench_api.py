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
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    # The HTTP surface shares one durable ledger between requests (otherwise an
    # idempotency_key could never be replayed or refused); point it at the
    # test's own directory so runs never inherit state from a previous run.
    monkeypatch.setenv("NEXUS_WORKBENCH_LEDGER", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("NEXUS_WORKBENCH_CAS", str(tmp_path / "cas"))
    monkeypatch.setenv("NEXUS_WORKBENCH_PASSPORT_KEY", "api-test-passport-key")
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

    def _execute(self, client: TestClient, **overrides) -> object:  # type: ignore[no-untyped-def]
        payload = {
            "project_id": "proj-1",
            "idempotency_key": "key-1",
            "plan": {"steps": 3},
            "clips": [_clip_payload()],
        }
        payload.update(overrides)
        return client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json=payload,
        )

    def test_execute_returns_the_sealed_receipt(self, client: TestClient) -> None:
        response = self._execute(client)
        body = response.json()
        assert len(body["rendered_artifact_sha256"]) == 64
        assert body["rendered_byte_size"] > 0
        assert body["render_verification"]["quality_ok"] is True
        assert body["render_verification"]["psnr_db"] > 40.0
        assert len(body["passport"]["merkle_root_sha256"]) == 64
        assert body["passport"]["prev_passport_sha256"] == "0" * 64
        assert body["idempotent_replay"] is False

    def test_identical_replay_returns_the_stored_report(self, client: TestClient) -> None:
        first = self._execute(client).json()
        second = self._execute(client).json()
        assert second["idempotent_replay"] is True
        assert second["revision_pin"] == first["revision_pin"]
        assert second["passport"] == first["passport"]

    def test_conflicting_replay_is_409(self, client: TestClient) -> None:
        assert self._execute(client).status_code == 200
        moved = _clip_payload()
        moved["timeline_start"] = "1/2"
        response = self._execute(client, clips=[moved])
        assert response.status_code == 409
        assert "different timeline manifest" in response.json()["detail"]

    def test_read_only_role_is_403(self, client: TestClient) -> None:
        response = self._execute(client, actor_role="viewer")
        assert response.status_code == 403
        assert "may not seal" in response.json()["detail"]

    def test_corrupt_content_address_is_422(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:  # type: ignore[no-untyped-def]
        real = tmp_path / "real-cas"
        real.mkdir()
        link = tmp_path / "cas-link"
        link.symlink_to(real)
        monkeypatch.setenv("NEXUS_WORKBENCH_CAS", str(link))
        response = self._execute(client, idempotency_key="key-cas")
        assert response.status_code == 422
        assert "must not be a symlink" in response.json()["detail"]

    def test_ledger_and_cas_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        monkeypatch.delenv("NEXUS_WORKBENCH_LEDGER", raising=False)
        monkeypatch.delenv("NEXUS_WORKBENCH_CAS", raising=False)
        ledger = api._workbench_ledger_path()
        assert ledger.endswith("nexus-workbench/ledger.db")
        assert api._workbench_cas_dir(ledger).endswith("nexus-workbench/cas")
        assert api._workbench_cas_dir(":memory:").endswith("nexus-workbench/cas")
        monkeypatch.setenv("NEXUS_WORKBENCH_LEDGER", ":memory:")
        monkeypatch.setenv("NEXUS_WORKBENCH_CAS", "/tmp/explicit-cas")
        assert api._workbench_ledger_path() == ":memory:"
        assert api._workbench_cas_dir(api._workbench_ledger_path()) == "/tmp/explicit-cas"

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
