"""Coverage: exercise the error/validation branches of the L4 API that the happy
paths never reach.

Every branch below is a fail-closed or validation answer that only fires on
malformed input, an unconfigured ledger or a mismatched actor — so the happy-path
suites never touch them.  These tests drive the real helpers and routes.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from nexus_ai_agent.api import studio_l4_certification_api as cert_api
from nexus_ai_agent.api.studio_l4_certification_api import derive_studio_caller_id
from nexus_ai_agent.api.studio_web import install_studio_web
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ActorRole,
    ActorStatus,
    L4CertificationLedgerStore,
)

_TOKEN = "l4-cov-branch-token"
_BASE = "/api/v1/studio/l4-certification"
_AUTH = {"Authorization": f"Bearer {_TOKEN}"}
# The server derives the caller principal from the bearer token; a payload
# actor_id that equals this skips the signature path and reaches the role check.
_CALLER = derive_studio_caller_id(_TOKEN)


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    cert_api.reset_ledger_cache()
    get_settings.cache_clear()
    try:
        yield
    finally:
        cert_api.reset_ledger_cache()
        get_settings.cache_clear()


def _app(monkeypatch: pytest.MonkeyPatch, *, db_path: object) -> FastAPI:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _TOKEN)
    monkeypatch.delenv(cert_api.ENV_L4_CERT_LEDGER_DB, raising=False)
    app = FastAPI()
    install_studio_web(app)
    app.state.l4_certification_db_path = db_path
    return app


def _client(monkeypatch: pytest.MonkeyPatch, *, db_path: object) -> TestClient:
    app = _app(monkeypatch, db_path=db_path)
    return TestClient(app, raise_server_exceptions=False)


# --------------------------------------------------------------------------- #
# _ledger_path_rejection_reason: the None and non-string arms.
# --------------------------------------------------------------------------- #
def test_rejection_reason_for_none_and_non_string() -> None:
    assert cert_api._ledger_path_rejection_reason(None) == "empty"
    assert cert_api._ledger_path_rejection_reason(12345) == "not_a_string"


# --------------------------------------------------------------------------- #
# _extract_telemetry_attestation_fields: a non-mapping payload is a TypeError.
# --------------------------------------------------------------------------- #
def test_telemetry_attestation_rejects_a_non_mapping() -> None:
    with pytest.raises(TypeError, match="must be a mapping"):
        cert_api._extract_telemetry_attestation_fields(["not", "a", "mapping"])  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# _current_ledger_or_none: cache hit, then a mounted store.
# --------------------------------------------------------------------------- #
def test_current_ledger_or_none_returns_the_cached_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, db_path=tmp_path / "cache.sqlite3")
    # First resolve populates the module cache.
    assert client.get(f"{_BASE}/readiness", headers=_AUTH).status_code == 200
    assert cert_api._current_ledger_or_none() is not None


def test_current_ledger_or_none_returns_a_mounted_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with L4CertificationLedgerStore(tmp_path / "mount.sqlite3") as store:
        app = _app(monkeypatch, db_path=tmp_path / "mount.sqlite3")
        app.state.l4_certification_ledger = store
        cert_api.reset_ledger_cache()

        request = type("_Request", (), {"app": app})()
        assert cert_api._current_ledger_or_none(request) is store  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# _resolve_ledger: Path.resolve ValueError -> fixed 503.
# --------------------------------------------------------------------------- #
def test_resolve_ledger_rejects_an_unresolvable_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, db_path=f"{tmp_path}/x.sqlite3")

    def _boom(self: Path) -> Path:
        raise ValueError("cannot resolve")

    monkeypatch.setattr(Path, "resolve", _boom)
    response = client.get(f"{_BASE}/readiness", headers=_AUTH)
    assert response.status_code == 503
    assert response.json()["error"] == "L4_LEDGER_UNAVAILABLE"


# --------------------------------------------------------------------------- #
# _verify_bound_actor: missing identity, unprovisioned actor, inactive actor,
# non-string actor, and the binding-secret ValueError -> 503.
# --------------------------------------------------------------------------- #
def _fake_request(principal: str | None = None) -> object:
    return type(
        "_Request",
        (),
        {
            "headers": {},
            "cookies": {},
            "state": type("_S", (), {"studio_principal_id": principal})(),
        },
    )()


def test_verify_bound_actor_unknown_caller_is_401(tmp_path: Path) -> None:
    store = L4CertificationLedgerStore(tmp_path / "vba.sqlite3")
    store.upsert_actor("other", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    with pytest.raises(HTTPException) as exc:
        cert_api._verify_bound_actor(
            _fake_request(principal=None),
            store,
            {},
            actor_field="actor_id",  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 401
    assert exc.value.detail == "missing_actor_identity"


def test_verify_bound_actor_inactive_actor_is_401(tmp_path: Path) -> None:
    store = L4CertificationLedgerStore(tmp_path / "vba2.sqlite3")
    store.upsert_actor(_CALLER, role=ActorRole.CERTIFIER, status=ActorStatus.SUSPENDED)
    with pytest.raises(HTTPException) as exc:
        cert_api._verify_bound_actor(
            _fake_request(principal=_CALLER),
            store,
            {},
            actor_field="actor_id",  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 401
    assert exc.value.detail == "actor_not_active"


def test_verify_bound_actor_unprovisioned_named_actor_is_403(tmp_path: Path) -> None:
    store = L4CertificationLedgerStore(tmp_path / "vba3.sqlite3")
    store.upsert_actor(_CALLER, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    with pytest.raises(HTTPException) as exc:
        cert_api._verify_bound_actor(
            _fake_request(principal=_CALLER),
            store,
            {"actor_id": "nobody"},
            actor_field="actor_id",  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 403
    assert exc.value.detail == "unprovisioned_certification_actor"


def test_verify_bound_actor_non_string_named_actor_is_403(tmp_path: Path) -> None:
    store = L4CertificationLedgerStore(tmp_path / "vba4.sqlite3")
    store.upsert_actor(_CALLER, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    with pytest.raises(HTTPException) as exc:
        cert_api._verify_bound_actor(
            _fake_request(principal=_CALLER),
            store,
            {"actor_id": 12345},
            actor_field="actor_id",  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 403


def test_verify_bound_actor_binding_secret_valueerror_is_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = L4CertificationLedgerStore(tmp_path / "vba5.sqlite3")
    store.upsert_actor(_CALLER, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    store.upsert_actor("other-actor", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    monkeypatch.delenv(cert_api.ENV_ACTOR_BINDING_SECRET, raising=False)

    def _raise(store: object = None) -> bytes:
        raise ValueError("no secret configured")

    monkeypatch.setattr(cert_api, "resolve_actor_binding_secret", _raise)
    with pytest.raises(HTTPException) as exc:
        cert_api._verify_bound_actor(
            _fake_request(principal=_CALLER),
            store,
            {"actor_id": "other-actor"},
            actor_field="actor_id",  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 503
    assert exc.value.detail == {"code": "INVALID_ACTOR_BINDING_CONFIGURATION"}


# --------------------------------------------------------------------------- #
# _is_known_operation: the registry fallback arm (no contract_registry).
# --------------------------------------------------------------------------- #
def test_is_known_operation_uses_the_surface_registry_fallback() -> None:
    class _Store:
        contract_registry = None

    assert cert_api._is_known_operation("timeline.trim", _Store()) is True
    assert cert_api._is_known_operation("does.not.exist", _Store()) is False


# --------------------------------------------------------------------------- #
# replay-verify validation branches.
# --------------------------------------------------------------------------- #
def test_replay_verify_trial_count_out_of_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, db_path=tmp_path / "rv.sqlite3")
    response = client.post(
        f"{_BASE}/replay-verify",
        json={"operation_id": "timeline.trim", "trial_count": 99},
        headers=_AUTH,
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "trial_count_out_of_range"


def test_replay_verify_invalid_operation_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, db_path=tmp_path / "rv2.sqlite3")
    response = client.post(
        f"{_BASE}/replay-verify",
        json={"operation_id": "timeline.trim", "trial_count": 3, "operation_payload": "nope"},
        headers=_AUTH,
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_operation_payload"


# --------------------------------------------------------------------------- #
# canary-evaluate validation branch.
# --------------------------------------------------------------------------- #
def test_canary_evaluate_invalid_observation_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(monkeypatch, db_path=tmp_path / "ce.sqlite3")
    response = client.post(
        f"{_BASE}/canary-evaluate",
        json={
            "operation_id": "timeline.trim",
            "canary_observations": 5,
            "canary_failures": 9,
            "baseline_latencies_ms": [20.0] * 32,
            "canary_latencies_ms": [20.1] * 32,
        },
        headers=_AUTH,
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_observation_counts"


# --------------------------------------------------------------------------- #
# certify-operation validation branches.
# --------------------------------------------------------------------------- #
def _certify_store(tmp_path: Path, role: ActorRole) -> L4CertificationLedgerStore:
    store = L4CertificationLedgerStore(tmp_path / f"cert-{role.value}.sqlite3")
    store.upsert_actor(_CALLER, role=role, status=ActorStatus.ACTIVE)
    return store


def _certify_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: ActorRole) -> TestClient:
    store = _certify_store(tmp_path, role)
    app = _app(monkeypatch, db_path=store._db_path)
    app.state.l4_certification_ledger = store
    return TestClient(app, raise_server_exceptions=False)


_CERTIFY_BODY: dict[str, object] = {
    "operation_id": "timeline.trim",
    "actor_id": _CALLER,
    "canary_observations": 10,
    "canary_failures": 0,
    "baseline_latencies_ms": [20.0] * 32,
    "canary_latencies_ms": [20.1] * 32,
}


def test_certify_trial_count_out_of_range(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _certify_client(tmp_path, monkeypatch, ActorRole.CERTIFIER)
    body = {**_CERTIFY_BODY, "trial_count": 0}
    response = client.post(f"{_BASE}/certify-operation", json=body, headers=_AUTH)
    assert response.status_code == 400
    assert response.json()["detail"] == "trial_count_out_of_range"


def test_certify_invalid_observation_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _certify_client(tmp_path, monkeypatch, ActorRole.CERTIFIER)
    body = {**_CERTIFY_BODY, "canary_observations": 3, "canary_failures": 8}
    response = client.post(f"{_BASE}/certify-operation", json=body, headers=_AUTH)
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_observation_counts"


def test_certify_invalid_operation_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _certify_client(tmp_path, monkeypatch, ActorRole.CERTIFIER)
    body = {**_CERTIFY_BODY, "operation_payload": "not-a-mapping"}
    response = client.post(f"{_BASE}/certify-operation", json=body, headers=_AUTH)
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_operation_payload"


def test_certify_invalid_run_golden_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _certify_client(tmp_path, monkeypatch, ActorRole.CERTIFIER)
    body = {**_CERTIFY_BODY, "run_golden_workflow": "yes"}
    response = client.post(f"{_BASE}/certify-operation", json=body, headers=_AUTH)
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_run_golden_workflow"


def test_certify_invalid_idempotency_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _certify_client(tmp_path, monkeypatch, ActorRole.CERTIFIER)
    body = {**_CERTIFY_BODY, "idempotency_key": "   "}
    response = client.post(f"{_BASE}/certify-operation", json=body, headers=_AUTH)
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_idempotency_key"


def test_certify_unauthorized_certifier_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _certify_client(tmp_path, monkeypatch, ActorRole.VIEWER)
    response = client.post(f"{_BASE}/certify-operation", json=_CERTIFY_BODY, headers=_AUTH)
    assert response.status_code == 403
    assert response.json()["detail"] == "unauthorized_certifier_role"


def test_certify_missing_or_forged_telemetry_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _certify_client(tmp_path, monkeypatch, ActorRole.CERTIFIER)
    response = client.post(f"{_BASE}/certify-operation", json=_CERTIFY_BODY, headers=_AUTH)
    assert response.status_code == 403
    assert response.json()["detail"] == "missing_or_forged_telemetry_signature"


# --------------------------------------------------------------------------- #
# approve-operation: unauthorized role and the unconfigured-ledger path.
# --------------------------------------------------------------------------- #
def test_approve_unauthorized_approver_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = L4CertificationLedgerStore(tmp_path / "appr.sqlite3")
    store.upsert_actor(_CALLER, role=ActorRole.VIEWER, status=ActorStatus.ACTIVE)
    app = _app(monkeypatch, db_path=store._db_path)
    app.state.l4_certification_ledger = store
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        f"{_BASE}/approve-operation",
        json={"operation_id": "timeline.trim", "approver_id": _CALLER},
        headers=_AUTH,
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "unauthorized_approver_role"


def test_approve_unconfigured_ledger_is_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FastAPI()
    install_studio_web(app)
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _TOKEN)
    monkeypatch.delenv(cert_api.ENV_L4_CERT_LEDGER_DB, raising=False)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        f"{_BASE}/approve-operation",
        json={"operation_id": "timeline.trim", "approver_id": _CALLER},
        headers=_AUTH,
    )
    assert response.status_code == 503
    assert response.json()["error"] == "L4_LEDGER_NOT_CONFIGURED"


# --------------------------------------------------------------------------- #
# get_certification_bundle: not-found.
# --------------------------------------------------------------------------- #
def test_get_certification_bundle_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = L4CertificationLedgerStore(tmp_path / "bundle.sqlite3")
    app = _app(monkeypatch, db_path=store._db_path)
    app.state.l4_certification_ledger = store
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(f"{_BASE}/bundles/nonexistent", headers=_AUTH)
    assert response.status_code == 404
    assert response.json()["detail"] == "bundle_not_found"


# --------------------------------------------------------------------------- #
# approve-operation happy path and get_certification_bundle found/unavailable.
# --------------------------------------------------------------------------- #
def test_approve_operation_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
    )

    store = L4CertificationLedgerStore(tmp_path / "appr2.sqlite3")
    store.upsert_actor(_CALLER, role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
    app = _app(monkeypatch, db_path=store._db_path)
    app.state.l4_certification_ledger = store
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        f"{_BASE}/approve-operation",
        json={"operation_id": "timeline.trim", "approver_id": _CALLER},
        headers=_AUTH,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["approver_id"] == _CALLER


def test_get_certification_bundle_unavailable_ledger_is_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FastAPI()
    install_studio_web(app)
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _TOKEN)
    monkeypatch.delenv(cert_api.ENV_L4_CERT_LEDGER_DB, raising=False)
    # A URL-shaped path makes _resolve_ledger raise _L4LedgerUnavailableError.
    monkeypatch.setenv(
        cert_api.ENV_L4_CERT_LEDGER_DB,
        f"{tmp_path}/postgresql://db:5432/l4",
    )
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(f"{_BASE}/bundles/some-id", headers=_AUTH)
    assert response.status_code == 503
    assert response.json()["error"] == "L4_LEDGER_UNAVAILABLE"


# --------------------------------------------------------------------------- #
# resolve_actor_binding_secret: empty bearer candidates are skipped.
# --------------------------------------------------------------------------- #
def test_resolve_actor_binding_secret_skips_empty_bearer_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    secret = "0123456789abcdef0123456789abcdef"  # 32 bytes, 16 distinct values
    monkeypatch.setenv(cert_api.ENV_ACTOR_BINDING_SECRET, secret)
    monkeypatch.delenv("NEXUS_DASHBOARD_TOKEN", raising=False)
    monkeypatch.setattr(
        "nexus_ai_agent.config.settings.get_settings",
        lambda: types.SimpleNamespace(api_dashboard_token=""),
    )
    result = cert_api.resolve_actor_binding_secret()
    assert isinstance(result, bytes) and len(result) == 32


# --------------------------------------------------------------------------- #
# _current_ledger_or_none: no cache and no request -> None.
# --------------------------------------------------------------------------- #
def test_current_ledger_or_none_returns_none_when_uncached_and_no_request() -> None:
    cert_api.reset_ledger_cache()
    assert cert_api._current_ledger_or_none(None) is None
    assert cert_api._current_ledger_or_none() is None


# --------------------------------------------------------------------------- #
# _get_surface_contract_registry: the singleton set inside the lock is returned.
# --------------------------------------------------------------------------- #
def test_get_surface_contract_registry_returns_cached_when_set_inside_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cert_api, "_SURFACE_REGISTRY_SINGLETON", None)
    sentinel = object()

    class _Lock:
        def __enter__(self) -> _Lock:
            # simulate a concurrent writer setting the singleton between the
            # outer check and the inner re-check
            cert_api._SURFACE_REGISTRY_SINGLETON = sentinel
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

    monkeypatch.setattr(cert_api, "_SURFACE_REGISTRY_LOCK", _Lock())
    result = cert_api._get_surface_contract_registry()
    assert result is sentinel
