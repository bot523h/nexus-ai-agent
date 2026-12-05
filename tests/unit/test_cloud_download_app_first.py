from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from nexus_ai_agent.bot import feature_handlers, handlers
from nexus_ai_agent.config.settings import Settings


@pytest.fixture
def download_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Any, ...]:
    monkeypatch.chdir(tmp_path)
    storage = Mock()
    for factory in ("ImageGenEngine", "SpeechEngine"):
        monkeypatch.setattr(handlers, factory, Mock())
    monkeypatch.setattr(handlers, "UnifiedCloudStorage", Mock(return_value=storage))
    monkeypatch.setattr(feature_handlers, "ReferralEngine", Mock())
    record = SimpleNamespace(
        file_name="example.bin", remote_path="example.bin", provider="mega", file_size=7
    )
    session = AsyncMock()
    session.exec.return_value.first = Mock(return_value=record)
    context_manager = AsyncMock()
    context_manager.__aenter__.return_value = session
    factory = Mock(return_value=context_manager)
    registered = handlers.build_handlers(
        graph=None,
        db_session_factory=factory,
        settings=Settings().model_copy(update={"allowed_user_ids": [42], "owner_telegram_id": 0}),
        presence=Mock(),
        storage=None,
    )
    callback = next(h.callback for h in registered if "download" in getattr(h, "commands", ()))
    message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=42), edited_message=None, message=message
    )
    return callback, storage, record, update


async def test_download_bound_provider_and_size_and_sends_verified_file(
    download_harness: tuple[Any, ...],
) -> None:
    callback, storage, record, update = download_harness
    sent: list[tuple[bytes, str, Any]] = []

    async def download(remote_key: str, local_path: Path, **kwargs: Any) -> dict[str, Any]:
        Path(local_path).write_bytes(b"payload")
        return {"success": True, "verified": True, "error": None}

    async def reply_document(*, document: Any, filename: str) -> None:
        sent.append((document.read(), filename, document))

    storage.download_file = AsyncMock(side_effect=download)
    update.message.reply_document.side_effect = reply_document
    await callback(update, SimpleNamespace(args=[record.file_name]))
    assert storage.download_file.await_args.kwargs == {"provider": "mega", "expected_size": 7}
    assert sent[0][:2] == (b"payload", "example.bin")
    assert sent[0][2].closed
    assert not list(Path("data/cloud_downloads").iterdir())


async def test_unverified_probe_is_never_sent(download_harness: tuple[Any, ...]) -> None:
    callback, storage, record, update = download_harness
    record.provider = ""

    async def download(remote_key: str, local_path: Path, **kwargs: Any) -> dict[str, Any]:
        Path(local_path).write_bytes(b"unverified")
        return {"success": True, "verified": False, "provenance": "unbound_probe", "error": None}

    storage.download_file = AsyncMock(side_effect=download)
    await callback(update, SimpleNamespace(args=[record.file_name]))
    update.message.reply_document.assert_not_awaited()
    assert "تأیید" in update.message.reply_text.await_args.args[0]
    assert not list(Path("data/cloud_downloads").iterdir())


async def test_provider_error_is_shown_without_sending(download_harness: tuple[Any, ...]) -> None:
    callback, storage, record, update = download_harness
    storage.download_file = AsyncMock(
        return_value={"success": False, "verified": False, "error": "not found on provider"}
    )
    await callback(update, SimpleNamespace(args=[record.file_name]))
    assert storage.download_file.await_args.kwargs == {"provider": "mega", "expected_size": 7}
    update.message.reply_document.assert_not_awaited()
    assert "not found on provider" in update.message.reply_text.await_args.args[0]


async def test_verified_result_without_file_reports_precise_error(
    download_harness: tuple[Any, ...],
) -> None:
    callback, storage, record, update = download_harness
    storage.download_file = AsyncMock(
        return_value={"success": True, "verified": True, "error": None}
    )
    await callback(update, SimpleNamespace(args=[record.file_name]))
    update.message.reply_document.assert_not_awaited()
    assert "verified file is missing" in update.message.reply_text.await_args.args[0]


async def test_verified_file_is_cleaned_if_message_disappears(
    download_harness: tuple[Any, ...],
) -> None:
    callback, storage, record, update = download_harness
    update.message = None

    async def download(remote_key: str, local_path: Path, **kwargs: Any) -> dict[str, Any]:
        local_path.write_bytes(b"payload")
        return {"success": True, "verified": True, "error": None}

    storage.download_file = AsyncMock(side_effect=download)
    await callback(update, SimpleNamespace(args=[record.file_name]))
    assert storage.download_file.await_args.kwargs == {"provider": "mega", "expected_size": 7}
    assert not list(Path("data/cloud_downloads").iterdir())
