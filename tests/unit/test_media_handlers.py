"""/image and /tts: what the handlers actually send, and what they leave open.

These exercise the callback returned by the *real* ``build_handlers``
registration, so the registration itself is covered too.  Telegram's ``Update``
and ``Message`` are recording doubles ([MOCK: Telegram Update/Message double]);
the engine result dicts are real and the media files are real files under
``tmp_path``.

The handle assertions use a recording wrapper around ``open``
([SEAM: recording wrapper]) rather than trusting the ``with`` statement: a
handler that opened a file and forgot to close it would still pass a test that
only checked the reply.
"""

from __future__ import annotations

import asyncio
import builtins
import io
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from nexus_ai_agent.bot import feature_handlers, handlers
from nexus_ai_agent.bot.media_result import IMAGE_FAILED_TEXT, TTS_FAILED_TEXT
from nexus_ai_agent.config.settings import Settings

Callback = Callable[..., Coroutine[Any, Any, None]]

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 64
MP3_BYTES = b"ID3\x04\x00\x00" + b"0" * 64


def _drain(handle: object) -> bytes:
    """The bytes a sent file object holds, read without closing it.

    Telegram would read the handle at this point; by the time the handler
    returns it is deliberately closed, so the bytes have to be taken here.
    """
    if not isinstance(handle, io.IOBase):
        return b""
    position = handle.tell()
    data: bytes = handle.read()
    handle.seek(position)
    return data


class _StubMessage:
    """Records replies and keeps a strong reference to whatever was sent."""

    def __init__(self) -> None:
        self.replies: list[str] = []
        self.photos: list[dict[str, object]] = []
        self.voices: list[dict[str, object]] = []

    async def reply_text(self, text: str, **kwargs: object) -> None:
        self.replies.append(text)

    async def reply_photo(self, **kwargs: object) -> None:
        # Read the bytes HERE, the way Telegram would: by the time the handler
        # returns the handle is deliberately closed.
        self.photos.append({**kwargs, "bytes": _drain(kwargs.get("photo"))})

    async def reply_voice(self, **kwargs: object) -> None:
        self.voices.append({**kwargs, "bytes": _drain(kwargs.get("voice"))})


def _update(user_id: int = 42) -> SimpleNamespace:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=-100),
        edited_message=None,
        message=_StubMessage(),
    )


def _context(*args: str) -> SimpleNamespace:
    return SimpleNamespace(args=list(args))


class _OpenRecorder:
    """Wraps ``builtins.open`` so every handle handed out can be checked.

    Only the real open is consulted: the file contents are read from disk, so a
    handler that fabricated a path would not get a handle at all.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.handles: list[io.IOBase] = []
        self._real_open = builtins.open
        recorded = self.handles
        real = self._real_open

        def wrapper(file: Any, *args: Any, **kwargs: Any) -> Any:
            handle = real(file, *args, **kwargs)
            recorded.append(handle)
            return handle

        monkeypatch.setattr(builtins, "open", wrapper)


@pytest.fixture()
def opened(monkeypatch: pytest.MonkeyPatch) -> _OpenRecorder:
    return _OpenRecorder(monkeypatch)


class _Engine:
    """A real-ish engine: returns a real dict and writes a real file."""

    def __init__(self, payload: Path | None, *, as_error: str | None = None) -> None:
        self._payload = payload
        self._as_error = as_error
        self.calls: list[dict[str, object]] = []

    async def generate(self, prompt: str, **kwargs: object) -> dict[str, object]:
        self.calls.append({"prompt": prompt, **kwargs})
        return self._result()

    async def text_to_speech(self, text: str, **kwargs: object) -> dict[str, object]:
        self.calls.append({"text": text, **kwargs})
        return self._result()

    def _result(self) -> dict[str, object]:
        # Exactly the shape both engines return: success/path/.../error.
        if self._as_error is not None:
            return {"success": False, "path": None, "error": self._as_error}
        return {"success": True, "path": str(self._payload), "error": None}


def _register(monkeypatch: pytest.MonkeyPatch, engine: object, command: str) -> Callback:
    """Run the real registration and return the callback bound to ``command``."""
    monkeypatch.setattr(handlers, "ImageGenEngine", lambda *a, **k: engine)
    monkeypatch.setattr(handlers, "SpeechEngine", lambda *a, **k: engine)
    monkeypatch.setattr(handlers, "UnifiedCloudStorage", Mock())
    monkeypatch.setattr(feature_handlers, "ReferralEngine", Mock())
    registered = handlers.build_handlers(
        graph=None,
        db_session_factory=Mock(),
        settings=Settings().model_copy(update={"allowed_user_ids": [42], "owner_telegram_id": 0}),
        presence=Mock(),
        storage=None,
    )
    for handler in registered:
        if command in getattr(handler, "commands", ()):
            return cast(Callback, handler.callback)
    raise AssertionError(f"/{command} is not registered")


@pytest.fixture()
def image_cmd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callback:
    target = tmp_path / "img.png"
    target.write_bytes(PNG_BYTES)
    return _register(monkeypatch, _Engine(target), "image")


@pytest.fixture()
def tts_cmd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callback:
    target = tmp_path / "speech.mp3"
    target.write_bytes(MP3_BYTES)
    return _register(monkeypatch, _Engine(target), "tts")


# -- /image: success ---------------------------------------------------------


def test_image_success_sends_exactly_one_photo_and_closes_the_handle(
    image_cmd: Callback, opened: _OpenRecorder
) -> None:
    update = _update()

    asyncio.run(image_cmd(update, _context("a", "cat", "samurai")))

    assert len(update.message.photos) == 1, update.message.replies
    assert update.message.replies == [], "a successful generation must not answer with text"
    assert update.message.photos[0]["caption"] == "🎨 a cat samurai"
    assert len(opened.handles) == 1, "exactly one handle is opened"
    assert opened.handles[0].closed is True, "the handle must be closed before the handler returns"


def test_image_success_streams_the_real_bytes(image_cmd: Callback) -> None:
    """The handler handed over a real file object holding the real file."""
    update = _update()

    asyncio.run(image_cmd(update, _context("a", "cat", "samurai")))

    photo = update.message.photos[0]
    assert photo["bytes"] == PNG_BYTES
    assert photo["photo"].closed is True


def test_image_style_prefix_is_parsed_and_the_caption_carries_the_prompt(
    image_cmd: Callback, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine = _Engine(tmp_path / "img2.png")
    (tmp_path / "img2.png").write_bytes(PNG_BYTES)
    callback = _register(monkeypatch, engine, "image")
    update = _update()

    asyncio.run(callback(update, _context("style:anime", "a", "cat", "samurai")))

    assert engine.calls[0]["prompt"] == "a cat samurai"
    assert engine.calls[0]["style"] == "anime"
    assert update.message.photos[0]["caption"] == "🎨 a cat samurai"


# -- /image: the failure shapes ---------------------------------------------


def test_image_error_beside_a_live_path_sends_no_photo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The file exists, but the engine failed: the user gets the message only."""
    # The old fallback line, reached through the real handler.
    callback = _register(monkeypatch, _Engine(None, as_error="❌ خطای API: 503"), "image")
    update = _update()

    asyncio.run(callback(update, _context("a", "cat")))

    assert update.message.photos == []
    assert update.message.replies == ["❌ خطای API: 503"]


def test_image_error_with_a_stale_file_on_disk_is_not_delivered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stale = tmp_path / "stale.png"
    stale.write_bytes(PNG_BYTES)
    engine = _Engine(stale)
    engine._as_error = "❌ تولید تصویر ناموفق بود. لطفاً دوباره تلاش کنید."
    callback = _register(monkeypatch, engine, "image")
    update = _update()

    asyncio.run(callback(update, _context("a", "cat")))

    assert update.message.photos == []
    assert update.message.replies == ["❌ تولید تصویر ناموفق بود. لطفاً دوباره تلاش کنید."]


def test_image_missing_file_reaches_the_fixed_failure_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This is the ``else: _reply("❌ Image generation failed.")`` line."""
    engine = _Engine(tmp_path / "never_written.png")
    callback = _register(monkeypatch, engine, "image")
    update = _update()

    asyncio.run(callback(update, _context("a", "cat")))

    assert update.message.photos == []
    assert update.message.replies == [IMAGE_FAILED_TEXT]
    assert update.message.replies == ["❌ Image generation failed."]


def test_image_directory_instead_of_file_reaches_the_fixed_failure_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "images"
    directory.mkdir()
    callback = _register(monkeypatch, _Engine(directory), "image")
    update = _update()

    asyncio.run(callback(update, _context("a", "cat")))

    assert update.message.photos == []
    assert update.message.replies == [IMAGE_FAILED_TEXT]


def test_image_exception_text_never_reaches_the_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leak = "❌ خطای API: /srv/secret/path.png"
    callback = _register(monkeypatch, _Engine(None, as_error=leak), "image")
    update = _update()

    asyncio.run(callback(update, _context("a", "cat")))

    assert update.message.replies == [IMAGE_FAILED_TEXT]


def test_image_usage_text_when_no_prompt_is_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    callback = _register(monkeypatch, _Engine(tmp_path / "x.png"), "image")
    update = _update()

    asyncio.run(callback(update, _context()))

    assert update.message.photos == []
    assert update.message.replies[0].startswith("🎨 Image Generation")


# -- /tts --------------------------------------------------------------------


def test_tts_success_sends_exactly_one_voice_and_closes_the_handle(
    tts_cmd: Callback, opened: _OpenRecorder
) -> None:
    update = _update()

    asyncio.run(tts_cmd(update, _context("Hello", "world")))

    assert len(update.message.voices) == 1, update.message.replies
    assert update.message.replies == []
    assert len(opened.handles) == 1
    assert opened.handles[0].closed is True


def test_tts_success_streams_the_real_bytes(tts_cmd: Callback) -> None:
    update = _update()

    asyncio.run(tts_cmd(update, _context("Hello", "world")))

    voice = update.message.voices[0]
    assert voice["bytes"] == MP3_BYTES
    assert voice["voice"].closed is True


def test_tts_language_prefix_is_parsed(
    tts_cmd: Callback, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine = _Engine(tmp_path / "s2.mp3")
    (tmp_path / "s2.mp3").write_bytes(MP3_BYTES)
    callback = _register(monkeypatch, engine, "tts")
    update = _update()

    asyncio.run(callback(update, _context("fa", "سلام", "دنیا")))

    assert engine.calls[0]["text"] == "سلام دنیا"
    assert engine.calls[0]["lang"] == "fa"


def test_tts_failure_message_has_exactly_one_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The doubled "❌ ❌ gTTS ..." the audit found, asserted exactly."""
    engine = _Engine(None, as_error="❌ gTTS نصب نشده. اجرا: pip install gTTS")
    callback = _register(monkeypatch, engine, "tts")
    update = _update()

    asyncio.run(callback(update, _context("Hello")))

    assert update.message.voices == []
    assert update.message.replies == ["❌ gTTS نصب نشده. اجرا: pip install gTTS"]
    assert update.message.replies[0].count("❌") == 1


def test_tts_missing_file_reaches_the_fixed_failure_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    callback = _register(monkeypatch, _Engine(tmp_path / "gone.mp3"), "tts")
    update = _update()

    asyncio.run(callback(update, _context("Hello")))

    assert update.message.voices == []
    assert update.message.replies == [TTS_FAILED_TEXT]
    assert update.message.replies == ["❌ TTS failed."]


def test_tts_exception_text_with_a_path_never_reaches_the_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leak = "❌ خطای TTS: [Errno 2] No such file or directory: '/srv/app/x.mp3'"
    callback = _register(monkeypatch, _Engine(None, as_error=leak), "tts")
    update = _update()

    asyncio.run(callback(update, _context("Hello")))

    assert update.message.replies == [TTS_FAILED_TEXT]


def test_tts_usage_text_when_no_text_is_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    callback = _register(monkeypatch, _Engine(tmp_path / "x.mp3"), "tts")
    update = _update()

    asyncio.run(callback(update, _context()))

    assert update.message.voices == []
    assert update.message.replies[0].startswith("🔊 Text to Speech")


def test_tts_language_code_without_text_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    callback = _register(monkeypatch, _Engine(tmp_path / "x.mp3"), "tts")
    update = _update()

    asyncio.run(callback(update, _context("en")))

    assert update.message.voices == []
    assert update.message.replies == ["❌ Provide text after language code."]
