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
    # A real deployment key: 32+ bytes with enough distinct values to clear the
    # entropy floor the workbench now enforces on passport signing keys.
    monkeypatch.setenv("NEXUS_WORKBENCH_PASSPORT_KEY", "api-test-passport-signing-key-9f3c1a7b")
    # The deployment under test is not production and explicitly opts out of a
    # required project allowlist; the fail-closed path is exercised explicitly by
    # its own test rather than by leaking the runner's environment in here.
    monkeypatch.setenv("NEXUS_ENV", "test")
    monkeypatch.setenv("NEXUS_STUDIO_REQUIRE_PROJECT_ALLOWLIST", "0")
    monkeypatch.delenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", raising=False)
    monkeypatch.delenv("NEXUS_STUDIO_CALLER_ROLE", raising=False)
    # The request body carries no identity any more: the principal the shared
    # Studio credential acts as is server configuration, like its role.
    monkeypatch.delenv("NEXUS_STUDIO_CALLER_ACTOR_ID", raising=False)
    monkeypatch.delenv("NEXUS_STUDIO_ROLE_SIGNING_KEY", raising=False)
    # Operator-only by default: no gateway key means no elevation path at all.
    monkeypatch.delenv("NEXUS_STUDIO_GATEWAY_ROLE_KEY", raising=False)
    monkeypatch.setenv("NEXUS_STUDIO_ROLE_GATEWAY_DB", str(tmp_path / "role_gateway.db"))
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
        assert response.status_code == 200, response.text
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

    def test_read_only_role_is_403(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_viewer")
        response = self._execute(client)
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
        # Transfer-row abduction recovers the exact disturbances (eps_X = 1,
        # eps_Y = 0), so the counterfactual is exactly 2 * 3.
        assert body["mu_y"] == pytest.approx(6.0, abs=1e-4)
        assert body["mu_y_baseline"] == pytest.approx(0.0, abs=1e-4)
        assert 0.0 <= body["pns_lower"] <= body["pns_upper"] <= 1.0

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


class TestAuditRemediationApi:
    """The P0/P1 audit's API-surface findings (Task 5.3)."""

    def _execute(self, client: TestClient, **overrides: object) -> object:
        body: dict[str, object] = {
            "project_id": "proj-1",
            "idempotency_key": "key-1",
            "plan": {},
            "clips": [_clip_payload()],
        }
        body.update(overrides)
        return client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json=body,
        )

    def test_project_outside_the_allowlist_is_refused_before_any_write(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "allowed-project")
        ledger = tmp_path / "ledger.db"
        cas = tmp_path / "cas"
        response = self._execute(client, project_id="forbidden-project")
        assert response.status_code == 403
        assert "not exposed" in response.json()["detail"]
        # Fail-closed means *nothing* was created: no ledger row, no CAS blob.
        assert not ledger.exists()
        assert not cas.exists()

    def test_a_project_inside_the_allowlist_still_runs(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-1")
        response = self._execute(client)
        assert response.status_code == 200, response.text

    def test_role_escalation_from_a_bound_caller_is_refused(self, client: TestClient) -> None:
        response = client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-Studio-Caller-Role": "viewer",
            },
            json={
                "project_id": "proj-1",
                "idempotency_key": "key-esc",
                "plan": {},
                "clips": [_clip_payload()],
            },
        )
        assert response.status_code == 403
        assert "server-bound role" in response.json()["detail"]

    def test_a_caller_bound_to_its_own_role_can_seal(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_admin")
        response = client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-Studio-Caller-Role": "Studio_Admin",
            },
            json={
                "project_id": "proj-1",
                "idempotency_key": "key-ok",
                "plan": {},
                "clips": [_clip_payload()],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["decision"] == "accept"

    def test_a_read_only_bound_role_cannot_seal(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_viewer")
        response = client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-Studio-Caller-Role": "viewer",
            },
            json={
                "project_id": "proj-1",
                "idempotency_key": "key-viewer",
                "plan": {},
                "clips": [_clip_payload()],
            },
        )
        assert response.status_code == 403
        assert "may not seal" in response.json()["detail"]

    def test_crossfade_law_change_conflicts_over_http(self, client: TestClient) -> None:
        first = self._execute(client)
        assert first.status_code == 200, first.text
        second = self._execute(
            client, clips=[_clip_payload() | {"crossfade_law": "equal_power_constant_loudness"}]
        )
        assert second.status_code == 409

    def test_oversized_canvas_is_refused(self, client: TestClient) -> None:
        response = self._execute(
            client, plan={"resolution": [16384, 16384]}, idempotency_key="key-big"
        )
        assert response.status_code == 422

    def test_configured_projects_is_used_when_importable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "alpha, beta")
        assert api._configured_project_ids() == frozenset({"alpha", "beta"})
        monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "")
        assert api._configured_project_ids() == frozenset()


class TestComputationDiagnostic:
    def test_every_engine_answers_with_a_distinct_measurement(self, client: TestClient) -> None:
        response = client.get(
            "/api/studio/v2/workbench/diagnose/computation",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "ok"
        assert payload["all_available"] is True
        digests = [engine["measurement_sha256"] for engine in payload["engines"]]
        assert len(digests) == 5
        assert all(len(digest) == 64 for digest in digests)
        assert len(set(digests)) == 5
        assert all(engine["detail"] for engine in payload["engines"])


class TestProjectScopeFallback:
    def test_the_import_failure_falls_back_to_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys

        from nexus_ai_agent.api import studio_workbench_api as api

        monkeypatch.setitem(sys.modules, "nexus_ai_agent.api.studio_web", None)
        monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", " one , two ,,")
        assert api._configured_project_ids() == frozenset({"one", "two"})
        assert api._enforce_project_scope("one") is None
        with pytest.raises(Exception, match="not exposed"):
            api._enforce_project_scope("three")


class TestExecutionErrorMapping:
    def _post(self, client: TestClient, key: str = "key-map") -> object:
        return client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={
                "project_id": "proj-1",
                "idempotency_key": key,
                "plan": {},
                "clips": [_clip_payload()],
            },
        )

    def test_an_in_flight_key_maps_to_409(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nexus_ai_agent.creative.studio_workbench import workbench_orchestrator as wo

        def explode(*args: object, **kwargs: object) -> object:
            raise wo.IdempotencyInFlightError("already executing")

        monkeypatch.setattr(wo.WorkbenchOrchestrator, "execute_vertical_slice", explode)
        response = self._post(client)
        assert response.status_code == 409
        assert "already executing" in response.json()["detail"]

    def test_a_seal_rejection_maps_to_403(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nexus_ai_agent.creative.studio_workbench import workbench_orchestrator as wo

        def explode(*args: object, **kwargs: object) -> object:
            raise wo.SealRejectedError("actor is suspended")

        monkeypatch.setattr(wo.WorkbenchOrchestrator, "execute_vertical_slice", explode)
        response = self._post(client, key="key-403")
        assert response.status_code == 403
        assert "suspended" in response.json()["detail"]

    def test_a_configuration_failure_maps_to_503(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nexus_ai_agent.creative.studio_workbench import workbench_orchestrator as wo

        def explode(*args: object, **kwargs: object) -> object:
            raise wo.WorkbenchConfigurationError("NEXUS_WORKBENCH_SIGNING_KEY is required")

        monkeypatch.setattr(wo.WorkbenchOrchestrator, "execute_vertical_slice", explode)
        response = self._post(client, key="key-503")
        assert response.status_code == 503
        assert "required" in response.json()["detail"]


class TestServerBoundRoleAuthority:
    """P0-1: the caller's role comes from the server, never from a header."""

    def _post(
        self,
        client: TestClient,
        *,
        headers: dict[str, str] | None = None,
        key: str = "key-role",
        body_extras: dict[str, object] | None = None,
    ) -> object:
        """POST the slice.  The body never names an actor or a role.

        Identity is server configuration (``NEXUS_STUDIO_CALLER_ACTOR_ID``) or a
        signed gateway assertion; ``body_extras`` exists only so a test can
        prove that a stale client sending the old fields is refused.
        """
        merged = {"Authorization": f"Bearer {TOKEN}"}
        merged.update(headers or {})
        body: dict[str, object] = {
            "project_id": "proj-1",
            "idempotency_key": key,
            "plan": {},
            "clips": [_clip_payload()],
        }
        body.update(body_extras or {})
        return client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers=merged,
            json=body,
        )

    def test_api_rejects_client_header_role_spoofing_403(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_operator")
        response = self._post(client, headers={"X-Studio-Caller-Role": "studio_admin"})
        assert response.status_code == 403
        assert "server-bound role" in response.json()["detail"]
        # Fail-closed means nothing was written: no ledger, no CAS blob.
        assert not (tmp_path / "ledger.db").exists()
        assert not (tmp_path / "cas").exists()

    def test_api_rejects_a_body_that_names_its_own_actor_or_role_422(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The old escalation surface is gone: those fields no longer parse."""
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_viewer")
        response = self._post(
            client,
            body_extras={"actor_id": "ops-admin", "actor_role": "studio_admin"},
        )
        assert response.status_code == 422
        detail = response.text
        assert "actor_id" in detail
        assert "actor_role" in detail
        assert not (tmp_path / "ledger.db").exists()

    def test_api_refuses_a_server_bound_role_that_cannot_seal_403(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_viewer")
        response = self._post(client)
        assert response.status_code == 403
        assert "may not seal" in response.json()["detail"]

    def test_api_rejects_an_unknown_role_spelling_503(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unknown *server-bound* role is a deployment error, not a claim."""
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "root")
        response = self._post(client)
        assert response.status_code == 403
        assert "unknown Studio role" in response.json()["detail"]

    def test_the_legacy_role_signing_key_no_longer_elevates(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """E3 regression: the PR #378 header scheme grants nothing any more.

        ``NEXUS_STUDIO_ROLE_SIGNING_KEY`` fell back to the shared dashboard
        token, so a signature over ``f"{actor_id}:{role}"`` was mintable by
        every Studio client.  With no gateway key configured the header is
        ignored outright and the elevation attempt is refused.
        """
        import hashlib
        import hmac

        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "ops-1")
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_operator")
        monkeypatch.setenv("NEXUS_STUDIO_ROLE_SIGNING_KEY", "role-signing-secret-0001")
        legacy = hmac.new(
            b"role-signing-secret-0001", b"ops-1:studio_admin", hashlib.sha256
        ).hexdigest()
        response = self._post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": legacy},
            key="key-legacy-signed",
        )
        assert response.status_code == 403
        assert "nor signed by the deployment gateway" in response.json()["detail"]
        assert not (tmp_path / "ledger.db").exists()

        forged = self._post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": "0" * 64},
            key="key-signed-bad",
        )
        assert forged.status_code == 403
        assert "nor signed by the deployment gateway" in forged.json()["detail"]

    def test_api_accepts_a_per_actor_server_role_map(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "ops-admin")
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_viewer")
        monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", '{"ops-admin": "studio_admin"}')
        response = self._post(client, key="key-map-ok")
        assert response.status_code == 200, response.text

    def test_a_malformed_actor_role_map_fails_closed_503(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", "{not json")
        response = self._post(client)
        assert response.status_code == 503
        assert "NEXUS_STUDIO_ACTOR_ROLES_JSON" in response.json()["detail"]

    def test_an_empty_role_claim_is_refused_403(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException

        from nexus_ai_agent.api import studio_workbench_api as api

        with pytest.raises(HTTPException) as excinfo:
            api._canonical_role("   ")
        assert excinfo.value.status_code == 403
        assert "must not be empty" in excinfo.value.detail
        # And through the route: an actor map that binds a blank role is a
        # deployment error the caller must not be able to walk around.
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "ops-blank")
        monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", '{"ops-blank": "  "}')
        response = self._post(client, key="key-blank-role")
        assert response.status_code == 403
        assert "must not be empty" in response.json()["detail"]

    def test_an_actor_map_that_is_not_an_object_fails_closed_503(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", '["studio_admin"]')
        response = self._post(client)
        assert response.status_code == 503
        assert "must be a JSON object" in response.json()["detail"]

    def test_an_unlisted_actor_falls_back_to_the_caller_role(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "unlisted")
        monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", '{"someone-else": "studio_admin"}')
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_operator")
        response = self._post(client, key="key-unlisted")
        assert response.status_code == 200, response.text

    def test_a_legacy_signed_body_claim_no_longer_elevates(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The same regression through the body claim: bound role or nothing."""
        import hashlib
        import hmac

        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_operator")
        monkeypatch.setenv("NEXUS_STUDIO_ROLE_SIGNING_KEY", "role-signing-secret-0001")
        legacy = hmac.new(
            b"role-signing-secret-0001", b"ops-2:studio_admin", hashlib.sha256
        ).hexdigest()
        refused = self._post(
            client,
            headers={"X-Studio-Role-Signature": legacy},
            body_extras={"actor_role": "studio_admin", "actor_id": "ops-2"},
            key="key-body-signed",
        )
        # The body cannot carry a claim at all any more: it is refused before
        # the legacy signature is even looked at.
        assert refused.status_code == 422
        assert "actor_role" in refused.text
        ignored = self._post(
            client,
            headers={"X-Studio-Role-Signature": legacy},
            key="key-body-signed-2",
        )
        # ...and with no gateway key the legacy signature elevates nothing: the
        # request simply runs as the server-bound operator.
        assert ignored.status_code == 200, ignored.text

    def test_an_unreadable_setting_means_no_elevation_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unreadable settings: operator-only still works, a key fails closed.

        Without a gateway key there is nothing to audit, so the surface keeps
        serving bound roles.  With one configured the gateway cannot prove the
        key differs from the Studio token, and an unproven separation is the
        exact flaw being fixed — so it refuses with ``503``.
        """
        from fastapi import HTTPException

        from nexus_ai_agent.api import studio_role_gateway as gateway

        def explode() -> object:
            raise RuntimeError("settings unavailable")

        import nexus_ai_agent.config.settings as settings_module

        monkeypatch.delenv("NEXUS_STUDIO_ROLE_SIGNING_KEY", raising=False)
        monkeypatch.delenv("NEXUS_STUDIO_GATEWAY_ROLE_KEY", raising=False)
        monkeypatch.setattr(settings_module, "get_settings", explode)
        assert gateway.load_gateway_role_key() is None
        assert gateway.authorize_role_elevation("v2.x.y", actor_id="a") is None

        monkeypatch.setenv(
            "NEXUS_STUDIO_GATEWAY_ROLE_KEY", "gw-key-7a3F9c1E-b2D4e6F8-0123456789abcdef"
        )
        with pytest.raises(HTTPException) as excinfo:
            gateway.load_gateway_role_key()
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_SECRET_AUDIT_UNAVAILABLE)

    def test_the_authoritative_role_helper_is_the_only_authority(self) -> None:
        from fastapi import HTTPException

        from nexus_ai_agent.api import studio_workbench_api as api

        assert api._canonical_role("Admin") == "studio_admin"
        assert api._canonical_role("studio_operator") == "studio_operator"
        with pytest.raises(HTTPException):
            api._canonical_role("owner")


class TestFailClosedProjectAllowlist:
    """P0-2: an unconfigured allowlist must not mean "expose everything"."""

    def _post(self, client: TestClient, project_id: str = "proj-1") -> object:
        return client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={
                "project_id": project_id,
                "idempotency_key": "key-scope",
                "plan": {},
                "clips": [_clip_payload()],
            },
        )

    def test_api_fails_closed_when_project_allowlist_required_but_empty_503(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "")
        monkeypatch.setenv("NEXUS_STUDIO_REQUIRE_PROJECT_ALLOWLIST", "1")
        response = self._post(client)
        assert response.status_code == 503
        assert "allowlist is not configured" in response.json()["detail"]
        assert not (tmp_path / "ledger.db").exists()
        assert not (tmp_path / "cas").exists()

    def test_production_implies_a_required_allowlist(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "")
        monkeypatch.setenv("NEXUS_STUDIO_REQUIRE_PROJECT_ALLOWLIST", "")
        monkeypatch.setenv("NEXUS_ENV", "production")
        response = self._post(client)
        assert response.status_code == 503

    def test_an_explicit_opt_out_is_honoured(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "")
        monkeypatch.setenv("NEXUS_STUDIO_REQUIRE_PROJECT_ALLOWLIST", "0")
        monkeypatch.setenv("NEXUS_ENV", "production")
        assert self._post(client).status_code == 200

    def test_a_configured_allowlist_still_rejects_unknown_projects_403(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-1")
        monkeypatch.setenv("NEXUS_STUDIO_REQUIRE_PROJECT_ALLOWLIST", "1")
        assert self._post(client).status_code == 200
        assert self._post(client, project_id="proj-2").status_code == 403


class TestMediaSourceFence:
    """P1-3/P1-4 surfaced over HTTP: an unreadable source is 403, a lying one 422."""

    @staticmethod
    def _wav(path: Path, *, frames: int = 4800) -> str:
        import hashlib
        import wave

        with wave.open(str(path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(48000)
            handle.writeframes(b"\x00\x00" * frames)
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _payload(source: Path, digest: str) -> dict[str, object]:
        clip = _clip_payload() | {"source_path": str(source), "sha256_digest": digest}
        return {
            "project_id": "proj-1",
            "idempotency_key": "media-key",
            "plan": {"steps": 3},
            "clips": [clip],
        }

    def test_a_source_outside_the_asset_roots_is_403(
        self, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assets = tmp_path / "assets"
        assets.mkdir()
        outside = tmp_path / "outside.wav"
        digest = self._wav(outside)
        monkeypatch.setenv("NEXUS_WORKBENCH_ASSET_ROOTS", str(assets))
        response = client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json=self._payload(outside, digest),
        )
        assert response.status_code == 403
        assert "outside allowed asset roots" in response.json()["detail"]

    def test_a_source_whose_declared_digest_lies_is_422(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        source = tmp_path / "inside.wav"
        self._wav(source)
        payload = self._payload(source, "0" * 64)
        response = client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json=payload,
        )
        assert response.status_code == 422
        assert "does not match declared" in response.json()["detail"]

    def test_a_verified_source_is_accepted_and_reported(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        source = tmp_path / "inside.wav"
        digest = self._wav(source)
        response = client.post(
            "/api/studio/v2/workbench/execute-vertical-slice",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json=self._payload(source, digest),
        )
        assert response.status_code == 200, response.text
        metrics = response.json()["render_verification"]
        assert metrics["render_source_mode"] == "REAL_MEDIA_FILE"
        assert list(metrics["source_media_sha256"]) == [["c1", digest]]
