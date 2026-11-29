"""Wave 6 final — the marketplace surface wired into the canonical Studio API.

``nexus_ai_agent.api.app.app`` mounts both marketplace routers behind
``require_studio_caller``. These tests instantiate the real application (the
same object uvicorn serves), pin its environment to a temporary database and
prove the fail-closed/open contract end to end:

* unauthenticated calls to ``/api/playground-marketplace/*`` — including the
  NEF federation bridge — fail closed with ``401`` (and ``503`` when the
  deployment has not configured a dashboard token at all);
* authenticated Studio callers get real bytes: ``200`` JSON, ``200`` full
  asset bytes, ``206`` for an HTTP Range slice;
* ``/api/playground-marketplace/federation/verify`` answers a deterministic,
  self-digested NEF readiness attestation (``PASS``) for the marketplace's
  two dependency lanes (MORPHEUS identity, PROMETHEUS governance).
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest

DASHBOARD_TOKEN = "dash-secret-0123456789abcdef"

HEALTH_URL = "/api/playground-marketplace/health"
BYTES_URL = (
    "/api/playground-marketplace/packs/core_appearance_essential_v1"
    "/assets/hair.bob.essential.001/bytes"
)
FEDERATION_URL = "/api/playground-marketplace/federation/verify"


@pytest.fixture()
def wired_app(tmp_path, monkeypatch) -> Iterator:
    """The canonical application pinned to a throwaway database."""
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", DASHBOARD_TOKEN)
    monkeypatch.setenv("NEXUS_DB_PATH", str(tmp_path / "app.sqlite"))
    monkeypatch.setenv("NEXUS_CHECKPOINT_PATH", str(tmp_path / "langgraph.sqlite"))
    monkeypatch.setenv("NEXUS_VECTOR_PATH", str(tmp_path / "vector.sqlite"))
    monkeypatch.setenv("NEXUS_MODEL_PATH", str(tmp_path / "model.gguf"))
    monkeypatch.setenv("NEXUS_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("CREATIVE_TEMP_DIR", str(tmp_path / "creative"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:p2-wave6-wiring")
    for name in (
        "NEXUS_DATABASE_URL",
        "DATABASE_URL",
        "NEXUS_STUDIO_PROJECT_IDS",
        "NEXUS_API_HMAC_KEY",
        "NEXUS_WEBHOOK_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)

    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()

    from nexus_ai_agent.api import app as api_app_module

    from fastapi.testclient import TestClient

    with TestClient(api_app_module.app) as client:
        yield client
    settings_module.get_settings.cache_clear()


@pytest.fixture()
def wired_app_unconfigured(tmp_path, monkeypatch) -> Iterator:
    """The same application with no deployment token configured."""
    monkeypatch.setenv("NEXUS_DB_PATH", str(tmp_path / "app.sqlite"))
    monkeypatch.setenv("NEXUS_CHECKPOINT_PATH", str(tmp_path / "langgraph.sqlite"))
    monkeypatch.setenv("NEXUS_VECTOR_PATH", str(tmp_path / "vector.sqlite"))
    monkeypatch.setenv("NEXUS_MODEL_PATH", str(tmp_path / "model.gguf"))
    monkeypatch.setenv("NEXUS_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("CREATIVE_TEMP_DIR", str(tmp_path / "creative"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:p2-wave6-wiring")
    for name in (
        "NEXUS_DATABASE_URL",
        "DATABASE_URL",
        "NEXUS_DASHBOARD_TOKEN",
        "NEXUS_STUDIO_PROJECT_IDS",
        "NEXUS_API_HMAC_KEY",
        "NEXUS_WEBHOOK_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)

    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()

    from nexus_ai_agent.api import app as api_app_module

    from fastapi.testclient import TestClient

    with TestClient(api_app_module.app) as client:
        yield client
    settings_module.get_settings.cache_clear()


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {DASHBOARD_TOKEN}"}


# --- the fail-closed contract --------------------------------------------------------


def test_unconfigured_deployment_fails_closed_503(wired_app_unconfigured) -> None:
    response = wired_app_unconfigured.get(HEALTH_URL)
    assert response.status_code == 503
    response = wired_app_unconfigured.get(FEDERATION_URL)
    assert response.status_code == 503
    response = wired_app_unconfigured.get(BYTES_URL, headers={"Range": "bytes=0-99"})
    assert response.status_code == 503


def test_missing_and_wrong_credentials_fail_closed_401(wired_app) -> None:
    anonymous = wired_app.get(HEALTH_URL)
    assert anonymous.status_code == 401

    wrong = wired_app.get(HEALTH_URL, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401

    wrong_scheme = wired_app.get(HEALTH_URL, headers={"Authorization": DASHBOARD_TOKEN})
    assert wrong_scheme.status_code == 401

    federation = wired_app.get(FEDERATION_URL)
    assert federation.status_code == 401

    sliced = wired_app.get(BYTES_URL, headers={"Range": "bytes=0-99"})
    assert sliced.status_code == 401

    posted = wired_app.post(
        "/api/playground-marketplace/evaluate", json={}
    )
    assert posted.status_code == 401


# --- the live surface -----------------------------------------------------------------


def test_authenticated_studio_caller_gets_200_json(wired_app) -> None:
    response = wired_app.get(HEALTH_URL, headers=_auth())
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["packs"] == 6


def test_authenticated_studio_caller_gets_asset_bytes_200_and_206(wired_app) -> None:
    full = wired_app.get(BYTES_URL, headers=_auth())
    assert full.status_code == 200
    assert full.headers["accept-ranges"] == "bytes"
    payload = full.content
    assert len(payload) > 100

    sliced = wired_app.get(BYTES_URL, headers={**_auth(), "Range": "bytes=0-99"})
    assert sliced.status_code == 206
    assert sliced.content == payload[:100]
    assert sliced.headers["content-range"] == f"bytes 0-99/{len(payload)}"


def test_authenticated_studio_caller_gets_nef_federation_attestation(wired_app) -> None:
    first = wired_app.get(FEDERATION_URL, headers=_auth())
    assert first.status_code == 200
    body = first.json()
    assert body["schema"] == "nexus.playground_marketplace.nef_bridge.v1"
    assert body["abi_version"] == "nef-abi-1"
    assert body["fleet_size"] == 15
    assert body["status"] == "PASS"
    lanes = {lane["engine_id"]: lane for lane in body["lanes"]}
    assert set(lanes) == {
        "nagar.morpheus.identity.v1",
        "nagar.prometheus.governance.v1",
    }
    for lane in lanes.values():
        assert lane["present"] is True
        assert lane["discoverable"] is True
        assert lane["preflight"] == "pass"
        assert lane["epistemic_state"] == "PASS"
    assert body["digest"].startswith("sha256:")

    # The attestation is deterministic: same host, same bytes.
    second = wired_app.get(FEDERATION_URL, headers=_auth())
    assert second.json()["digest"] == body["digest"]
    assert json.dumps(second.json(), sort_keys=True) == json.dumps(body, sort_keys=True)
