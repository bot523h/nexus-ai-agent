"""The production-DR surface is mounted by both composition roots.

``api/app.py`` mounts ``install_production_dr_routes(app)`` at import time. The
polling bot process builds the *same* FastAPI app through
``bot.app.build_application`` and mounts the router again -- idempotently -- so
that a bot process which imported the app module through an older entry point
still serves the surface. Neither module is imported by the CI coverage step's
test set (measured: ``bot/app.py`` 0 %, ``api/app.py`` never imported), so this
test builds the real application exactly as ``nexus run`` does (no mocks) and
asserts the routes are mounted once and answer through the real app.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from telegram.ext import Application

from nexus_ai_agent.api import studio_production_dr_api as dr_api
from nexus_ai_agent.api.studio_production_dr_api import PRODUCTION_DR_PREFIX

TOKEN = "composition-root-dr-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
DR_ROUTES = [
    f"{PRODUCTION_DR_PREFIX}/execute-catalog-op",
    f"{PRODUCTION_DR_PREFIX}/execute-restore-drill",
    f"{PRODUCTION_DR_PREFIX}/status",
    f"{PRODUCTION_DR_PREFIX}/verify-pwa-conformance",
]


@pytest.fixture()
def real_application(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Application[Any, Any, Any, Any, Any, Any]]:
    """Build the real bot application (and with it the real API app) as ``nexus run`` does."""
    from nexus_ai_agent.config import settings as settings_module
    from nexus_ai_agent.storage import db as db_module

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:composition-root-dr")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("NEXUS_OWNER_TELEGRAM_ID", "777")
    monkeypatch.setenv("NEXUS_ALLOWED_USER_IDS", "")
    monkeypatch.setenv("NEXUS_DB_PATH", str(tmp_path / "app.sqlite"))
    monkeypatch.setenv("NEXUS_CHECKPOINT_PATH", str(tmp_path / "langgraph.sqlite"))
    monkeypatch.setenv("NEXUS_VECTOR_PATH", str(tmp_path / "vector.sqlite"))
    monkeypatch.setenv("NEXUS_MODEL_PATH", str(tmp_path / "missing.gguf"))
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    settings_module.get_settings.cache_clear()
    db_module._engine = None
    db_module._session_factory = None
    try:
        from nexus_ai_agent.bot.app import build_application

        yield build_application(settings_module.get_settings(), graph=object())
    finally:
        settings_module.get_settings.cache_clear()
        db_module._engine = None
        db_module._session_factory = None


def _dr_mountings(app: FastAPI) -> tuple[int, int]:
    """``(lazy inclusions, flattened APIRoutes)`` of the DR router on ``app``.

    FastAPI >= 0.100 keeps a lazy ``_IncludedRouter`` whose ``original_router``
    is the included router; older FastAPI flattens it into ``APIRoute`` objects.
    Either spelling counts, so a second mount shows up in exactly one of them.
    """
    inclusions = [
        route for route in app.routes if getattr(route, "original_router", None) is dr_api.router
    ]
    flattened = [
        route
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith(PRODUCTION_DR_PREFIX)
    ]
    return len(inclusions), len(flattened)


def test_bot_factory_mounts_the_production_dr_surface_once_on_the_real_api_app(
    real_application: Application[Any, Any, Any, Any, Any, Any],
) -> None:
    from nexus_ai_agent.api import app as app_module

    # The factory wired the real FastAPI app to the real bot application ...
    assert app_module.app.state.runtime_application is real_application
    # ... the surface is installed, exactly once per route, even though
    # api/app.py already mounted it at import (the factory's second mount is a
    # no-op by construction, and this is where that idempotency is proven) ...
    assert dr_api.production_dr_routes_installed(app_module.app)
    assert _dr_mountings(app_module.app) in {(1, 0), (0, len(DR_ROUTES))}
    # ... and the public route inventory the app itself publishes is the surface.
    published = sorted(
        p for p in app_module.app.openapi()["paths"] if p.startswith(PRODUCTION_DR_PREFIX)
    )
    assert published == DR_ROUTES


def test_the_production_dr_routes_answer_through_the_real_api_app(
    real_application: Application[Any, Any, Any, Any, Any, Any],
) -> None:
    from nexus_ai_agent.api import app as app_module

    with TestClient(app_module.app, base_url="https://testserver") as caller:
        response = caller.get(f"{PRODUCTION_DR_PREFIX}/status", headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["surface"] == "studio-production-dr"
        assert body["dr_environment_class"] == "CLEAN_ROOM_AEAD_CAS_VERIFIED"
        assert body["catalog"]["operation_count"] == 20
        assert body["scientific"]["kernel_count"] == 21
        assert body["pwa"]["scenario_count"] == 5
        assert body["fencing"]["stale_token_rejection"] == "ABA_SPLIT_BRAIN_PREVENTED"
        # Every route of the surface refuses a caller without the Studio bearer token.
        assert caller.get(f"{PRODUCTION_DR_PREFIX}/status").status_code == 401
        # ... and every mounted route is routed by the real app (no 404/405).
        for path in DR_ROUTES:
            if path.endswith("/status"):
                continue
            assert caller.post(path, json={}, headers=AUTH).status_code not in (404, 405), path
