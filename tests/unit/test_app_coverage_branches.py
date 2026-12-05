"""Branch coverage for the legacy ``app.py`` lanes: HMAC, video-edit
validation, database readiness and the Telegram webhook.

The end-to-end suites cover the happy paths. This file drives the refusal and
guard branches those suites do not reach: a non-numeric HMAC timestamp, the
"both sources" / "blank video_url" video-edit validations, the postgres-
required-but-empty readiness guard, an unparsable Telegram update, and the
video-edit job handler's missing-local-source refusal.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from nexus_ai_agent.api import app as app_module
from nexus_ai_agent.api.app import (
    _database_readiness,
    _video_edit_job_handler,
    require_hmac_signature,
)


def _run(coro):
    return asyncio.run(coro)


class _FakeRequest:
    def __init__(self, headers: dict[str, str]) -> None:
        self._headers = headers

    def headers_get(self, key: str) -> str | None:
        return self._headers.get(key)

    @property
    def headers(self) -> dict[str, str]:  # type: ignore[override]
        return self._headers


# --------------------------------------------------------------------------- #
# require_hmac_signature: a non-numeric timestamp is a 401.
# --------------------------------------------------------------------------- #
def test_require_hmac_signature_rejects_a_non_numeric_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NEXUS_API_HMAC_KEY", "test-key")
    app_module.get_settings.cache_clear()
    request = _FakeRequest({"X-NEXUS-Timestamp": "not-a-number", "X-NEXUS-Signature": "deadbeef"})
    with pytest.raises(HTTPException) as exc:
        _run(require_hmac_signature(request))  # type: ignore[arg-type]
    assert exc.value.status_code == 401
    assert exc.value.detail == "invalid signature timestamp"


# --------------------------------------------------------------------------- #
# create_video_edit_job: the two "bad source combination" validations.
# --------------------------------------------------------------------------- #
@pytest.fixture()
def _no_hmac(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _allow(_request: Any) -> None:
        return None

    monkeypatch.setattr(app_module, "require_hmac_signature", _allow)


def test_video_edit_rejects_both_file_and_video_url(
    _no_hmac: None,
) -> None:
    client = TestClient(app_module.app)
    response = client.post(
        "/creative/video-edit",
        files={"file": ("clip.mp4", b"data", "video/mp4")},
        data={"video_url": "https://cdn.example.com/v.mp4"},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Provide only one video source"


def test_video_edit_rejects_a_blank_video_url(_no_hmac: None) -> None:
    client = TestClient(app_module.app)
    response = client.post(
        "/creative/video-edit",
        content=urlencode({"video_url": "   "}),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "video_url must not be empty"


# --------------------------------------------------------------------------- #
# _database_readiness: postgres required but NEXUS_DATABASE_URL empty.
# --------------------------------------------------------------------------- #
def test_database_readiness_reports_postgres_required_but_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nexus_ai_agent.storage.db as db_mod

    monkeypatch.setattr(db_mod, "enforce_postgres_policy", lambda: None)
    monkeypatch.setattr(db_mod, "postgres_required", lambda: True)
    ok, detail = _run(_database_readiness())
    assert ok is False
    assert detail == "postgresql (required) but NEXUS_DATABASE_URL is empty"


# --------------------------------------------------------------------------- #
# telegram_webhook: an update PTB cannot parse is a 400, not a 500.
# --------------------------------------------------------------------------- #
def test_telegram_webhook_returns_400_for_an_unparsable_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = TestClient(app_module.app)
    client.app.state.webhook_secret = "shared-secret"

    class _App:
        bot = None
        update_queue: Any = None

    client.app.state.webhook_application = _App()
    try:
        # update_id is present (so parse_update does not short-circuit to None),
        # but the payload is malformed for PTB's Update.de_json.
        payload = {"update_id": 1, "message": "not-a-message-object"}
        response = client.post(
            "/webhook/telegram",
            json=payload,
            headers={"X-Telegram-Bot-Api-Secret-Token": "shared-secret"},
        )
        assert response.status_code == 400
        assert response.json()["error"] == "unparsable update"
    finally:
        # /readyz reads app.state.webhook_application before runtime_application;
        # a leaked webhook_application with no bot_data would force startup_ok
        # False in every later readyz test (order-dependent failure). Remove the
        # state we set so this test cannot leak into the rest of the suite.
        for key in ("webhook_application", "webhook_secret"):
            client.app.state._state.pop(key, None)


# --------------------------------------------------------------------------- #
# _video_edit_job_handler: no local source is a RuntimeError.
# --------------------------------------------------------------------------- #
def test_video_edit_job_handler_raises_when_no_local_source() -> None:
    with pytest.raises(RuntimeError, match="No local video source available"):
        _run(_video_edit_job_handler({"source": "not-a-url", "cleanup_path": None}))


# --------------------------------------------------------------------------- #
# _video_edit_job_handler: http(s) source download + FFmpeg failure.
# --------------------------------------------------------------------------- #
def test_video_edit_job_handler_downloads_http_source_and_fails_on_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"\x00\x00\x00video-bytes")

    async def _fake_download(_source: str) -> str:
        return str(video)

    def _raise_ffmpeg(*args, **kwargs):
        raise AssertionError("execute_ffmpeg_commands should be a coroutine")

    async def _fail_ffmpeg(*args, **kwargs):
        class _Result:
            success = False
            error_message = "ffmpeg codec error"

            def model_dump(self):
                return {"success": False}

        return _Result()

    async def _fake_analyze(*args, **kwargs):
        return {"commands": []}

    monkeypatch.setattr(app_module, "_download_video_to_temp", _fake_download)
    monkeypatch.setattr(app_module, "analyze_video_with_gemini", _fake_analyze)
    monkeypatch.setattr(app_module, "execute_ffmpeg_commands", _fail_ffmpeg)

    with pytest.raises(RuntimeError, match="ffmpeg codec error"):
        _run(
            _video_edit_job_handler(
                {"source": "https://cdn.example.com/clip.mp4", "cleanup_path": None}
            )
        )


# --------------------------------------------------------------------------- #
# _database_readiness: the postgres happy probe (connect + SELECT 1 + dispose).
# --------------------------------------------------------------------------- #
def test_database_readiness_probes_a_live_postgres_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlalchemy.ext.asyncio as sqlalchemy_async

    import nexus_ai_agent.storage.db as db_mod

    class _Conn:
        async def execute(self, _statement):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _FakeEngine:
        def __init__(self):
            self.disposed = False

        def connect(self):
            return _Conn()

        async def dispose(self):
            self.disposed = True

    engine = _FakeEngine()

    def _fake_create(_url, connect_args=None):
        return engine

    monkeypatch.setattr(sqlalchemy_async, "create_async_engine", _fake_create)
    monkeypatch.setattr(db_mod, "enforce_postgres_policy", lambda: "postgresql://u:p@h:5432/db")
    monkeypatch.setattr(db_mod, "postgres_required", lambda: True)
    ok, detail = _run(_database_readiness())
    assert ok is True
    assert detail == "postgresql"
    assert engine.disposed is True
