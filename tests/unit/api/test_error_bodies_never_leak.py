"""LK-1: no exception text and no filesystem path in any HTTP error body.

Defect **LK-1** (remediation v3.13.0).  On unmodified main the slice answered
``POST /execute`` for an out-of-root path with

    400 {"detail": "unrecognised media container: /etc/hostname"}

and ~60 further sites in ``src/nexus_ai_agent/api/`` rendered ``str(exc)``,
which is whatever an ``OSError``, a ``sqlite3.OperationalError`` or a workspace
error happened to say — including the path it failed on.

Every test here *forces a real failure* whose message contains a unique sentinel
under a directory that does not exist, then asserts the response body contains
none of: the sentinel, ``Traceback``, ``/tmp/``, ``/home/``, ``sqlite3.``,
``OperationalError`` or ``Errno``.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from nexus_ai_agent.api.app import app
from nexus_ai_agent.api.error_codes import (
    FORBIDDEN_MARKERS,
    fixed_detail,
    looks_like_a_leak,
    sanitize_detail,
)

FORBIDDEN = (
    "Traceback",
    "/tmp/",
    "/home/",
    "sqlite3.",
    "OperationalError",
    "Errno",
)


def _assert_clean(body: str, sentinel: str) -> None:
    assert sentinel not in body, body
    for marker in FORBIDDEN:
        assert marker not in body, (marker, body)


@pytest.fixture
def sentinel() -> str:
    return f"nx-secret-{uuid.uuid4().hex}"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "lk1-token")
    from nexus_ai_agent.config.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


# --------------------------------------------------------------------------- #
# The sanitizer itself
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "leaking",
    [
        "unrecognised media container: /tmp/nx-secret-abc/clip.avi",
        "[Errno 2] No such file or directory: '/home/x/y'",
        "sqlite3.OperationalError: unable to open database file",
        "Traceback (most recent call last): ...",
        "object at 0x7f00deadbeef",
        "workspace/uploads/private/clip.mp4",
        "C:\\Users\\someone\\secret.txt",
    ],
)
def test_a_leaking_detail_is_replaced_by_a_fixed_code(leaking: str) -> None:
    assert looks_like_a_leak(leaking)
    assert sanitize_detail(leaking, status_code=400) == "error_400"


@pytest.mark.parametrize(
    "clean",
    [
        "invalid request marker",
        "source_in must be an exact 'n' or 'n/d'",
        "project is not allowlisted",
        "session not found",
        "0/1",
    ],
)
def test_a_clean_detail_passes_through_untouched(clean: str) -> None:
    assert not looks_like_a_leak(clean)
    assert sanitize_detail(clean, status_code=400) == clean


def test_the_sanitizer_walks_containers() -> None:
    detail: Any = {"code": "X", "message": "/tmp/nx-secret-1/a.bin", "extra": ["/home/a"]}
    cleaned = sanitize_detail(detail, status_code=422)
    assert cleaned["code"] == "X"
    assert cleaned["message"] == "error_422"
    assert cleaned["extra"] == ["error_422"]


def test_every_forbidden_marker_is_recognised() -> None:
    for marker in FORBIDDEN_MARKERS:
        assert looks_like_a_leak(f"prefix {marker} suffix"), marker


def test_fixed_detail_is_the_documented_shape() -> None:
    assert fixed_detail("SOME_CODE") == {"code": "SOME_CODE"}
    assert fixed_detail("SOME_CODE", "a sentence") == {"code": "SOME_CODE", "message": "a sentence"}


# --------------------------------------------------------------------------- #
# Real forced failures through the running app
# --------------------------------------------------------------------------- #


def test_readyz_never_echoes_a_database_path(
    client: TestClient, sentinel: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real unreadable database path must not appear in /readyz."""
    from nexus_ai_agent.api import app as app_module

    missing = Path("/nonexistent") / sentinel / "db.sqlite3"
    monkeypatch.setenv("NEXUS_DATABASE_URL", f"sqlite:///{missing}")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{missing}")
    response = client.get("/readyz")
    try:
        app_module.get_settings.cache_clear()
    except AttributeError:  # pragma: no cover - defensive
        pass
    _assert_clean(response.text, sentinel)
    assert response.status_code in {200, 503}


def test_readyz_is_a_fixed_reason_and_healthz_stays_liveness_only(
    client: TestClient,
) -> None:
    """The two probes stay distinct (SRE decision #384), and /readyz is fixed text."""
    ready = client.get("/readyz")
    assert ready.headers["content-type"].startswith("text/plain")
    assert ready.text in {"ok", "NOT_READY", "DATABASE_UNAVAILABLE", "STARTUP_NOT_COMPLETE"}
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}


def test_the_real_media_route_returns_a_code_not_the_containers_complaint(
    client: TestClient, sentinel: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real decode failure on a real file answers a fixed code."""
    from nexus_ai_agent.api.studio_real_media_slice_api import reset_cached_orchestrators
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        RealMediaVerticalSliceOrchestrator,
    )

    root = tmp_path / sentinel
    root.mkdir(parents=True)
    junk = root / "not-media.bin"
    junk.write_bytes(b"\x00" * 4096)
    monkeypatch.setenv("NEXUS_MEDIA_INPUT_ROOT", str(root))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_STAGE_DIR", str(tmp_path / "stage"))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_CAS_DIR", str(tmp_path / "cas"))
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "renderer-1")
    reset_cached_orchestrators()
    seed = RealMediaVerticalSliceOrchestrator(db_path=tmp_path / "api.db", cas_dir=tmp_path / "cas")
    seed.register_actor("renderer-1", "studio_admin")
    seed.close()
    try:
        response = client.post(
            "/api/v1/studio/real-media-slice/execute",
            json={
                "project_id": "proj-a",
                "idempotency_key": "lk1-k1",
                "source_path": "not-media.bin",
                "source_in": "0/1",
                "source_out": "6/24",
                "frame_rate": "24/1",
                "operations": ["portrait.retouch_skin"],
            },
            headers={"Authorization": "Bearer lk1-token"},
        )
    finally:
        reset_cached_orchestrators()
    assert response.status_code in {400, 422}, response.text
    body = response.text
    _assert_clean(body, sentinel)
    assert "not-media.bin" not in body
    detail = response.json()["detail"]
    code = detail["code"] if isinstance(detail, dict) else detail
    assert code.isupper() or code.startswith("error_"), code


def test_an_unopenable_workspace_is_not_echoed(
    client: TestClient, sentinel: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real SQLite open failure on the IBPC lane answers a fixed code."""
    broken = f"/nonexistent/{sentinel}/auth.sqlite3"
    monkeypatch.setenv("NEXUS_STUDIO_AUTH_DB", broken)
    monkeypatch.setenv("NEXUS_STUDIO_WORKSPACE_ROOT", f"/nonexistent/{sentinel}")
    response = client.get(
        "/api/studio/projects/proj-a/ibpc/sessions/sess-1",
        headers={"Authorization": "Bearer lk1-token", "X-Nexus-Principal-Token": "tok"},
    )
    _assert_clean(response.text, sentinel)
    assert response.status_code >= 400


def test_the_server_log_keeps_the_real_diagnostic(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """The refusal is honest in both directions: fixed body, real log line."""
    from nexus_ai_agent.api.error_codes import public_error_detail

    exc = sqlite3.OperationalError("unable to open database file /tmp/nx-secret-9/x.db")
    with caplog.at_level(logging.ERROR):
        detail = public_error_detail(exc, code="WORKSPACE_UNAVAILABLE")
    assert detail == {"code": "WORKSPACE_UNAVAILABLE"}
    assert "nx-secret-9" in caplog.text


def test_an_http_exception_rendered_by_the_app_is_sanitized() -> None:
    """The net is installed on the *app*, not only at the converted call sites."""
    import asyncio

    from starlette.exceptions import HTTPException as StarletteHTTPException

    handler = None
    for key, candidate in app.exception_handlers.items():
        if isinstance(key, type) and issubclass(key, StarletteHTTPException):
            handler = candidate
            break
    assert handler is not None, sorted(map(str, app.exception_handlers))
    leaking = StarletteHTTPException(status_code=418, detail="failed at /tmp/nx-secret-42/f.bin")
    response = asyncio.run(handler(None, leaking))
    assert response.status_code == 418
    body = response.body.decode()
    assert "nx-secret-42" not in body
    assert "/tmp/" not in body
    assert body == '{"detail":"error_418"}'
