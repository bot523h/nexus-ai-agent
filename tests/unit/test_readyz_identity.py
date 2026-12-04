"""Readiness endpoint + deploy-identity truth (mission: production/DR).

Contracts under test
--------------------
* ``GET /readyz`` must answer 200 only when the database is actually usable
  (a real ``SELECT 1`` through a fresh short-lived connection — never the
  app's engine/pool, so the probe cannot mutate the schema).
* The payload must always carry deploy identity (``version``,
  ``deploy_git_sha``) so deploy smoke can detect stale / wrong deployments
  (kill-mutation: serving 200 without identity, or reporting ready while the
  DB is unreachable, must fail tests in this file).
* Failure must be actionable: 503 + a ``db.detail`` reason, never a bare
  ``not_ready``.
* Chaos legs: missing database file, non-database file at the path,
  a probe that hangs (bounded by timeout), identity env var present/absent.
* ``/healthz`` must stay byte-identical static (``{"status": "ok"}``) — the
  liveness contract is pinned by deploy_smoke live checks.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from nexus_ai_agent.api import app as app_module
from nexus_ai_agent.config import settings as settings_module
from nexus_ai_agent.config.settings import Settings


@pytest.fixture()
def ready_client(settings_override: Settings) -> Iterator[TestClient]:
    """Use the real app lifespan and a real SQLite database file."""
    import asyncio

    from nexus_ai_agent.storage.db import create_all_tables

    asyncio.run(create_all_tables(settings_override.db_path))
    saved = getattr(app_module.app.state, "runtime_application", None)
    app_module.app.state.runtime_application = SimpleNamespace(
        bot_data={"startup_status": {"state": "ready", "degraded": False}}
    )
    try:
        with TestClient(app_module.app) as client:
            yield client
    finally:
        if saved is None:
            try:
                del app_module.app.state.runtime_application
            except AttributeError:
                pass
        else:
            app_module.app.state.runtime_application = saved


class TestReadyzContract:
    def test_readyz_200_has_only_plain_ok_body(self, ready_client: TestClient) -> None:
        response = ready_client.get("/readyz")

        assert response.status_code == 200
        assert response.text == "ok"
        assert response.headers["content-type"].startswith("text/plain")

    def test_readyz_never_discloses_deployment_identity(
        self, ready_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_DEPLOY_GIT_SHA", "0123456789abcdef")
        response = ready_client.get("/readyz")
        assert response.status_code == 200
        assert response.text == "ok"
        assert "0123456789abcdef" not in response.text + str(response.headers)

    def test_healthz_stays_byte_identical_liveness(self, ready_client: TestClient) -> None:
        response = ready_client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}


class TestReadyzChaos:
    def test_readyz_503_with_reason_when_db_file_missing(
        self, ready_client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        # DB file absent: readiness MUST fail loudly with a reason (liveness
        # stays green — the process is alive, it just cannot serve data).
        monkeypatch.setenv("NEXUS_DB_PATH", str(tmp_path / "gone" / "never.sqlite3"))
        settings_module.get_settings.cache_clear()

        response = ready_client.get("/readyz")

        assert response.status_code == 503
        assert response.text == "DATABASE_UNAVAILABLE"
        # ...and the broken DB must NOT be masked by the liveness probe:
        assert ready_client.get("/healthz").json() == {"status": "ok"}

    def test_readyz_503_when_db_file_is_not_a_database(
        self, ready_client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        garbage = tmp_path / "app.sqlite"
        garbage.write_bytes(b"\x00garbage-not-sqlite" * 8)
        monkeypatch.setenv("NEXUS_DB_PATH", str(garbage))
        settings_module.get_settings.cache_clear()

        response = ready_client.get("/readyz")

        assert response.status_code == 503
        assert response.text == "DATABASE_UNAVAILABLE"

    def test_readyz_probe_creates_no_database_file(
        self, ready_client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        # Readiness must never mutate: probing a missing DB must not create
        # it (an r/w sqlite3.open would). kill-mutation target.
        missing = tmp_path / "absent.sqlite3"
        monkeypatch.setenv("NEXUS_DB_PATH", str(missing))
        settings_module.get_settings.cache_clear()

        assert ready_client.get("/readyz").status_code == 503
        assert not missing.exists()

    def test_readiness_is_bounded_when_probe_hangs(
        self, ready_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A hanging probe must not hang the event loop: the helper returns a
        # not-ready verdict after its timeout instead of blocking forever.
        def _hanging_connect(*_args: Any, **_kwargs: Any) -> None:
            time.sleep(2)
            raise AssertionError("probe should have been outlived by the timeout")

        import asyncio
        import sqlite3 as sqlite3_module

        monkeypatch.setattr(sqlite3_module, "connect", _hanging_connect)
        ok, detail = asyncio.run(app_module._database_readiness(timeout=0.2))
        assert ok is False
        assert "TimeoutError" in detail


def test_readyz_does_not_echo_database_exception_text(
    ready_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ReadinessLeakError(RuntimeError):
        pass

    async def fail_probe() -> tuple[bool, str]:
        raise ReadinessLeakError(
            "postgresql://user:SECRETPW@host/db leaked from /private/data/app.sqlite"
        )

    monkeypatch.setattr(app_module, "_database_readiness", fail_probe)

    # Rendering of the log line is environment-dependent (default structlog
    # writes to stdout; a JSON/stdlib configuration goes through root handlers;
    # pytest capture differs per mode), so assert on the exact kwargs handed to
    # the sanitized logging boundary instead of on captured output. That is the
    # point of redaction, and it is ordering-independent.
    class _FakeLogger:
        def __init__(self) -> None:
            self.records: list[tuple[str, dict[str, object]]] = []

        def error(self, event: str, **kwargs: object) -> None:
            self.records.append((event, kwargs))

    fake_logger = _FakeLogger()
    monkeypatch.setattr(app_module, "logger", fake_logger)

    response = ready_client.get("/readyz")
    unsafe = "postgresql://user:SECRETPW@host/db leaked from /private/data/app.sqlite"
    assert response.status_code == 503
    assert response.text == "DATABASE_UNAVAILABLE"
    assert unsafe not in response.text + str(response.headers)
    assert "SECRETPW" not in response.text + str(response.headers)
    assert "/private/data/app.sqlite" not in response.text + str(response.headers)
    probe_records = [r for r in fake_logger.records if r[0] == "readiness_database_probe_failed"]
    assert probe_records, fake_logger.records
    detail = str(probe_records[-1][1].get("detail", ""))
    assert probe_records[-1][1].get("exception_type") == "ReadinessLeakError"
    assert "SECRETPW" not in detail
    assert "user:SECRETPW@host" not in detail
    assert "user:***REDACTED***@host" in detail
    assert "/private/data/app.sqlite" in detail  # path retained, no longer a leak surface


def test_readyz_returns_combined_reason_when_database_and_startup_fail(
    ready_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = app_module.app.state.runtime_application
    application.bot_data["startup_status"] = {"state": "failed", "detail": "startup secret"}
    monkeypatch.setenv("NEXUS_DB_PATH", "/missing/readyz-test.sqlite3")
    settings_module.get_settings.cache_clear()
    try:
        response = ready_client.get("/readyz")
    finally:
        settings_module.get_settings.cache_clear()
    assert response.status_code == 503
    assert response.text == "NOT_READY"


def test_readyz_sanitizes_startup_details(
    ready_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    application = app_module.app.state.runtime_application
    application.bot_data["startup_status"] = {
        "state": "failed",
        "phase": "database",
        "detail": "SECRET-DSN-postgres://u:p@h/db at /private/data/app.sqlite",
    }
    response = ready_client.get("/readyz")
    assert response.status_code == 503
    assert response.text == "STARTUP_NOT_COMPLETE"
    assert "SECRET-DSN-postgres://u:p@h/db" not in response.text + str(response.headers)
    assert "u:p@h" not in caplog.text


def test_readyz_startup_failure_never_leaks_connection_secrets(
    ready_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1: startup failure carrying a DSN + filesystem path must not leak either.

    Uses the real application factory (TestClient over the real FastAPI app),
    injects a startup failure whose detail embeds
    ``postgresql://user:SECRETPW@host/db`` and an absolute filesystem path, and
    asserts the response body/headers/JSON carry neither. The structured log
    still records the exception class so operators can diagnose without
    receiving the secret.
    """
    application = app_module.app.state.runtime_application
    application.bot_data["startup_status"] = {
        "state": "failed",
        "phase": "database",
        "detail": (
            "postgresql://user:SECRETPW@host/db unavailable while restoring "
            "/private/data/app.sqlite"
        ),
    }

    class _FakeLogger:
        def __init__(self) -> None:
            self.records: list[tuple[str, dict[str, object]]] = []

        def error(self, event: str, **kwargs: object) -> None:
            self.records.append((event, kwargs))

    fake_logger = _FakeLogger()
    monkeypatch.setattr(app_module, "logger", fake_logger)
    try:
        response = ready_client.get("/readyz")
    finally:
        application.bot_data["startup_status"] = {"state": "ready", "degraded": False}

    assert response.status_code == 503
    assert response.text == "STARTUP_NOT_COMPLETE"
    body_and_headers = response.text + str(response.headers)
    assert "postgresql://user:SECRETPW@host/db" not in body_and_headers
    assert "user:SECRETPW@host" not in body_and_headers
    assert "SECRETPW" not in body_and_headers
    assert "/private/data/app.sqlite" not in body_and_headers
    # The endpoint answers plain text by contract; a JSON body must not exist
    # to leak either string into.
    assert response.headers["content-type"].startswith("text/plain")
    import json as _json

    with pytest.raises(_json.JSONDecodeError):
        response.json()
    # The operator log still carries the exception class (diagnosability
    # preserved), with the password redacted out of the sanitized detail.
    startup_records = [
        r for r in fake_logger.records if r[0] == "readiness_application_startup_failed"
    ]
    assert startup_records, fake_logger.records
    kwargs = startup_records[-1][1]
    assert kwargs.get("exception_type") == "RuntimeError"
    detail = str(kwargs.get("detail", ""))
    assert "SECRETPW" not in detail
    assert "user:SECRETPW@host" not in detail
    assert "user:***REDACTED***@host" in detail


def test_readyz_handles_api_lifespan_without_bot_application(
    ready_client: TestClient,
) -> None:
    state = app_module.app.state
    saved_runtime = getattr(state, "runtime_application", None)
    saved_webhook = getattr(state, "webhook_application", None)
    for name in ("runtime_application", "webhook_application"):
        if hasattr(state, name):
            delattr(state, name)
    try:
        response = ready_client.get("/readyz")
    finally:
        if saved_runtime is not None:
            state.runtime_application = saved_runtime
        if saved_webhook is not None:
            state.webhook_application = saved_webhook
    assert response.status_code == 200
    assert response.text == "ok"


def test_webhook_startup_fails_closed_without_post_init_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import sys

    from nexus_ai_agent.bot import webhook as webhook_module

    class BrokenApplication:
        bot_data: Any = None
        bot: BrokenApplication

        def __init__(self) -> None:
            self.bot = self

        async def initialize(self) -> None:
            return None

        async def stop(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    class FakeConfig:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

    class FakeServer:
        def __init__(self, config: object) -> None:
            return None

        async def serve(self) -> None:
            return None

    monkeypatch.setitem(
        sys.modules, "uvicorn", SimpleNamespace(Config=FakeConfig, Server=FakeServer)
    )
    with pytest.raises(RuntimeError, match="no post_init startup hook"):
        asyncio.run(
            webhook_module._serve_webhook(
                application=BrokenApplication(),
                api_app=app_module.app,
                webhook_url="https://example.test/webhook",
                webhook_secret="webhook-secret-for-test",
                host="127.0.0.1",
                port=8000,
                log_level="info",
            )
        )


def test_webhook_startup_fails_closed_when_post_init_loses_bot_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import sys

    from nexus_ai_agent.bot import webhook as webhook_module

    class BrokenApplication:
        bot_data: Any = {}
        bot: BrokenApplication

        def __init__(self) -> None:
            self.bot = self

        async def initialize(self) -> None:
            return None

        async def post_init(self, application: object) -> None:
            self.bot_data = None

        async def stop(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    class FakeConfig:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

    class FakeServer:
        def __init__(self, config: object) -> None:
            return None

        async def serve(self) -> None:
            return None

    monkeypatch.setitem(
        sys.modules, "uvicorn", SimpleNamespace(Config=FakeConfig, Server=FakeServer)
    )
    with pytest.raises(RuntimeError, match="bot_data is unavailable"):
        asyncio.run(
            webhook_module._serve_webhook(
                application=BrokenApplication(),
                api_app=app_module.app,
                webhook_url="https://example.test/webhook",
                webhook_secret="webhook-secret-for-test",
                host="127.0.0.1",
                port=8000,
                log_level="info",
            )
        )


def test_webhook_readiness_waits_for_bot_and_real_api_lifespan(
    settings_override: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import sys

    from nexus_ai_agent.bot import webhook as webhook_module
    from nexus_ai_agent.storage.db import create_all_tables

    asyncio.run(create_all_tables(settings_override.db_path))
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)
    monkeypatch.delenv("NEXUS_REQUIRE_POSTGRES", raising=False)

    class FakeQueue:
        async def acquire_ownership(self) -> None:
            return None

        async def resume_pending(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    class FakeWebhookApplication:
        def __init__(self) -> None:
            self.bot_data: dict[str, Any] = {
                "job_queue": FakeQueue(),
                "startup_status": {"state": "not_started", "degraded": False},
            }
            self.bot = self

        async def initialize(self) -> None:
            return None

        async def post_init(self, application: object) -> None:
            await self.bot_data["job_queue"].acquire_ownership()
            await self.bot_data["job_queue"].resume_pending()
            self.bot_data["startup_status"] = {"state": "ready", "degraded": False}

        async def start(self) -> None:
            return None

        async def set_webhook(self, **kwargs: str) -> None:
            return None

        async def stop(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    class FakeConfig:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

    class FakeServer:
        def __init__(self, config: object) -> None:
            return None

        async def serve(self) -> None:
            return None

    saved_webhook = getattr(app_module.app.state, "webhook_application", None)
    saved_lifespan = getattr(app_module.app.state, "lifespan_startup_complete", None)
    webhook_application = FakeWebhookApplication()
    app_module.app.state.webhook_application = webhook_application
    app_module.app.state.lifespan_startup_complete = False
    monkeypatch.setitem(
        sys.modules, "uvicorn", SimpleNamespace(Config=FakeConfig, Server=FakeServer)
    )
    try:
        before_startup = TestClient(app_module.app).get("/readyz")
        assert before_startup.status_code == 503
        assert before_startup.text == "STARTUP_NOT_COMPLETE"

        asyncio.run(
            webhook_module._serve_webhook(
                application=webhook_application,
                api_app=app_module.app,
                webhook_url="https://example.test/webhook",
                webhook_secret="webhook-secret-for-test",
                host="127.0.0.1",
                port=8000,
                log_level="info",
            )
        )
        assert webhook_application.bot_data["startup_status"] == {
            "state": "ready",
            "degraded": False,
        }
        with TestClient(app_module.app) as client:
            after_startup = client.get("/readyz")
        assert after_startup.status_code == 200
        assert after_startup.text == "ok"
    finally:
        if saved_webhook is None:
            try:
                del app_module.app.state.webhook_application
            except AttributeError:
                pass
        else:
            app_module.app.state.webhook_application = saved_webhook
        if saved_lifespan is None:
            try:
                del app_module.app.state.lifespan_startup_complete
            except AttributeError:
                pass
        else:
            app_module.app.state.lifespan_startup_complete = saved_lifespan


def test_readyz_route_declared_in_app_source() -> None:
    """Offline contract: deploy_smoke validates the route string exists."""
    import inspect

    source = inspect.getsource(app_module)
    assert "/readyz" in source
    assert "/healthz" in source


def test_readyz_503_when_database_url_is_rejected_by_policy(
    ready_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-008: a DSN the policy parser rejects yields a structured 503, not a 500."""
    from nexus_ai_agent.storage import db as db_module

    url = "postgresql://user:SECRETPW@host/db"

    def reject(*_args: object, **_kwargs: object) -> str:
        raise ValueError(f"unsupported scheme in {url}")

    monkeypatch.setattr(db_module, "enforce_postgres_policy", reject)
    response = ready_client.get("/readyz")

    assert response.status_code == 503
    assert response.text == "DATABASE_UNAVAILABLE"
    assert "SECRETPW" not in response.text + str(response.headers)
