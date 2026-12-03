"""W5 — ``401`` is decided before the request body is ever decoded.

FastAPI validates the body *inside* dependency solving, so ``RequestValidationError``
wins the race against ``dependencies=[Depends(require_studio_caller)]``.  On this
router that produced:

    POST /certify-operation   body ``{not json``, no Authorization  -> 422 json_invalid
    POST /certify-operation   body ``{not json``, valid bearer      -> 422 json_invalid
    POST /certify-operation   body ``[]``,        no Authorization  -> 401

An unauthenticated caller could therefore probe the body contract, and a 401 on
these routes was only ever reachable with a *well-formed* body — which means the
authentication guarantee was conditional on input the attacker controls.

``L4AuthenticatedAPIRoute`` now authenticates from the raw headers before the
base route handler runs.  The matrix below is the contract: for every malformed
body shape, unauthenticated is 401 and authenticated is 4xx-but-not-401.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus_ai_agent.api import studio_l4_certification_api as cert_api
from nexus_ai_agent.api.studio_web import install_studio_web
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ActorRole,
    ActorStatus,
    L4CertificationLedgerStore,
)

_TOKEN = "w5-auth-before-body-token"
_BASE = "/api/v1/studio/l4-certification"

# Every shape a client can put on the wire that is not a JSON object.
_MALFORMED_BODIES: dict[str, str] = {
    "truncated_json": "{not json",
    "json_array": json.dumps([]),
    "json_string": json.dumps("hello"),
    "json_number": "42",
    "json_null": "null",
    "bare_text": "just some text",
    "empty": "",
    "unclosed_object": '{"operation_id": ',
    "nul_escape_in_json": '{"operation_id": "a\\u0000b"}',
}

_POST_ROUTES = (
    "/certify-operation",
    "/approve-operation",
    "/replay-verify",
    "/canary-evaluate",
)


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    cert_api.reset_ledger_cache()
    get_settings.cache_clear()
    try:
        yield
    finally:
        cert_api.reset_ledger_cache()
        get_settings.cache_clear()


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    db_dir = tmp_path / "db"
    kr_dir = tmp_path / "kr"
    db_dir.mkdir()
    kr_dir.mkdir()
    db_path = db_dir / "w5.sqlite3"
    kr_path = kr_dir / "w5.keyring.json"
    with L4CertificationLedgerStore(db_path, keyring_path=kr_path) as store:
        store.upsert_actor(
            cert_api.derive_studio_caller_id(_TOKEN),
            role=ActorRole.CERTIFIER,
            status=ActorStatus.ACTIVE,
        )
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _TOKEN)
    monkeypatch.setenv(cert_api.ENV_L4_CERT_LEDGER_DB, str(db_path))
    monkeypatch.setenv("NEXUS_L4_CERT_KEYRING_PATH", str(kr_path))
    get_settings.cache_clear()
    cert_api.reset_ledger_cache()
    app = FastAPI()
    install_studio_web(app)
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("route", _POST_ROUTES)
@pytest.mark.parametrize("case", sorted(_MALFORMED_BODIES))
def test_unauthenticated_malformed_body_is_always_401(
    client: TestClient, route: str, case: str
) -> None:
    response = client.post(
        f"{_BASE}{route}",
        content=_MALFORMED_BODIES[case],
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 401, (
        f"{route} with body {case!r} answered {response.status_code} ({response.text[:120]}) "
        "— the body was decoded before authentication"
    )
    assert response.json()["detail"] == "authentication required"


@pytest.mark.parametrize("route", _POST_ROUTES)
@pytest.mark.parametrize("case", sorted(_MALFORMED_BODIES))
def test_authenticated_malformed_body_is_never_401(
    client: TestClient, route: str, case: str
) -> None:
    response = client.post(
        f"{_BASE}{route}",
        content=_MALFORMED_BODIES[case],
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_TOKEN}",
        },
    )
    assert response.status_code != 401, (
        f"{route} rejected a valid bearer for body {case!r}"
    )
    assert 400 <= response.status_code < 500, response.text


def test_wrong_and_missing_tokens_both_401_before_body(client: TestClient) -> None:
    for headers in (
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": "Basic " + _TOKEN},
        {"Authorization": "Bearer "},
    ):
        response = client.post(
            f"{_BASE}/certify-operation",
            content="{not json",
            headers={**headers, "Content-Type": "application/json"},
        )
        assert response.status_code == 401, (headers, response.status_code)


def test_401_body_never_echoes_the_body_or_the_token(client: TestClient) -> None:
    marker = "SUPER-SECRET-MARKER-42"
    response = client.post(
        f"{_BASE}/certify-operation",
        content='{"operation_id": "' + marker,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 401
    assert marker not in response.text
    assert _TOKEN not in response.text


def test_session_cookie_also_authenticates_before_the_body(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cookie path must be settled at the same point as the bearer path."""
    from nexus_ai_agent.api.studio_session import SESSION_COOKIE, issue_session_value

    cookie, _expires = issue_session_value(_TOKEN)
    response = client.post(
        f"{_BASE}/certify-operation",
        content="{not json",
        headers={"Content-Type": "application/json", "Cookie": f"{SESSION_COOKIE}={cookie}"},
    )
    assert response.status_code != 401, response.text


def test_route_class_is_actually_installed() -> None:
    """A subclass nobody mounts is a comment.  Assert every route uses it."""
    assert cert_api.router.route_class is cert_api.L4AuthenticatedAPIRoute
    for route in cert_api.router.routes:
        assert isinstance(route, cert_api.L4AuthenticatedAPIRoute), (
            f"{getattr(route, 'path', route)!r} bypasses the authenticate-first route class"
        )


def test_get_routes_are_not_body_checked(client: TestClient) -> None:
    """GET has no body, so the guard must not fire spuriously."""
    response = client.get(f"{_BASE}/readiness")
    assert response.status_code == 401  # still authenticated, just by the dependency
    authed = client.get(f"{_BASE}/readiness", headers={"Authorization": f"Bearer {_TOKEN}"})
    assert authed.status_code == 200, authed.text


def test_handler_still_receives_the_parsed_body(client: TestClient) -> None:
    """The guard must not consume or rewind the body stream."""
    body: dict[str, Any] = {
        "operation_id": "timeline.trim",
        "trial_count": 3,
        "operation_payload": {
            "clip_asset_id": "asset-1",
            "in_point_us": 500_000,
            "out_point_us": 3_000_000,
        },
    }
    response = client.post(
        f"{_BASE}/replay-verify",
        json=body,
        headers={"Authorization": f"Bearer {_TOKEN}"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["operation_id"] == "timeline.trim"
    assert response.json()["trial_count"] == 3
