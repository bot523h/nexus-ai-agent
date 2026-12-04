"""/image: the engine's result contract, the photo handle, the error text and the logs.

The defects pinned here were audited at ``f463a9f6``:

* the engine returns ``{"path": ...}`` but the handler read ``file_path``, so a
  *successful* generation was answered with "Image generation failed.";
* ``open(...)`` was passed straight into ``reply_photo`` and never closed;
* the engine's exception branch put the raw exception text into the reply;
* the client followed redirects with no scheme/address validation;
* both image cache log calls carried the full prompt.

The handler runs through the REAL registration: ``build_handlers`` is called
with recording fakes and the callback registered for the ``image`` command is
the one exercised ([SEAM: recording wrapper]).  The only network seam is
``httpx.MockTransport`` ([MOCK-SEAM: transport only]).
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import inspect
import textwrap
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import httpx
import pytest
import structlog

from nexus_ai_agent.bot import feature_handlers, handlers
from nexus_ai_agent.config.settings import Settings
from nexus_ai_agent.features import image_gen

# A structurally valid PNG header: signature + IHDR + IEND (69 bytes).
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)

Handler = Callable[[httpx.Request], httpx.Response]
Callback = Callable[..., Coroutine[Any, Any, None]]

PROMPT = "a cat samurai"
#: What the user reads on failure: the fixed engine text, with no exception
#: detail and no doubled decoration.
ENGINE_ERROR_TEXT = "❌ تولید تصویر ناموفق بود. لطفاً دوباره تلاش کنید."


class _StubMessage:
    """Records replies and keeps a strong reference to whatever ``reply_photo`` got."""

    def __init__(self) -> None:
        self.replies: list[str] = []
        self.photos: list[dict[str, object]] = []

    async def reply_text(self, text: str, **kwargs: object) -> None:
        self.replies.append(text)

    async def reply_photo(self, **kwargs: object) -> None:
        self.photos.append({"photo": kwargs.get("photo"), "caption": kwargs.get("caption")})


def _update(user_id: int = 42) -> SimpleNamespace:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=-100),
        edited_message=None,
        message=_StubMessage(),
    )


def _context(*args: str) -> SimpleNamespace:
    return SimpleNamespace(args=list(args))


class _Transport:
    """Installs an ``httpx.MockTransport`` into the engine module only."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.sent: list[httpx.Request] = []
        # Captured BEFORE the first patch: re-reading httpx.AsyncClient inside
        # __call__ would wrap the previous factory and silently ignore the new
        # handler.
        self._real_client = httpx.AsyncClient

    def __call__(self, handler: Handler) -> list[httpx.Request]:
        self.sent.clear()
        real_client = self._real_client
        recorded = self.sent

        def wrapped(request: httpx.Request) -> httpx.Response:
            recorded.append(request)
            return handler(request)

        def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs.pop("transport", None)
            return real_client(*args, transport=httpx.MockTransport(wrapped), **kwargs)

        # ``image_gen.httpx`` IS the httpx module object; monkeypatch restores it.
        self._monkeypatch.setattr(httpx, "AsyncClient", factory)
        return self.sent


@pytest.fixture()
def engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> image_gen.ImageGenEngine:
    """A REAL engine writing into tmp_path (the default output dir is relative)."""
    monkeypatch.setattr(image_gen, "_image_cache", {})
    monkeypatch.setattr(image_gen, "_last_request", {})
    monkeypatch.chdir(tmp_path)
    return image_gen.ImageGenEngine(output_dir=str(tmp_path / "images"))


@pytest.fixture()
def transport(monkeypatch: pytest.MonkeyPatch) -> _Transport:
    return _Transport(monkeypatch)


@pytest.fixture()
def image_callback(monkeypatch: pytest.MonkeyPatch, engine: image_gen.ImageGenEngine) -> Callback:
    """Run the real registration and return the callback bound to ``/image``."""
    monkeypatch.setattr(handlers, "ImageGenEngine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(handlers, "SpeechEngine", Mock())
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
        if "image" in getattr(handler, "commands", ()):
            return cast(Callback, handler.callback)
    raise AssertionError("/image is not registered")


def test_success_delivers_one_photo_and_closes_the_handle(
    image_callback: Callback, transport: _Transport, tmp_path: Path
) -> None:
    sent = transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    update = _update()

    asyncio.run(image_callback(update, _context("style:anime", "a", "cat", "samurai")))

    assert len(sent) == 1
    assert update.message.replies == [], "a successful generation must not answer with text"
    assert len(update.message.photos) == 1, update.message.replies
    assert update.message.photos[0]["caption"] == "🎨 a cat samurai"
    handle = update.message.photos[0]["photo"]
    assert hasattr(handle, "closed"), "reply_photo must receive a file object, not bytes"
    assert handle.closed is True, "the photo handle must be closed before the handler returns"
    written = list((tmp_path / "images").glob("*.png"))
    assert len(written) == 1
    assert written[0].read_bytes() == PNG_BYTES


def test_engine_exception_text_never_reaches_the_user(
    image_callback: Callback, transport: _Transport
) -> None:
    def explode(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("SECRET-ENGINE-DETAIL /etc/passwd")

    transport(explode)
    update = _update()

    asyncio.run(image_callback(update, _context("a", "cat", "samurai")))

    assert update.message.photos == []
    assert len(update.message.replies) == 1
    text = update.message.replies[0]
    assert "SECRET-ENGINE-DETAIL" not in text
    assert "/etc/passwd" not in text
    assert text == ENGINE_ERROR_TEXT


def test_a_redirect_is_refused_and_the_target_is_never_contacted(
    image_callback: Callback, transport: _Transport
) -> None:
    def redirect_then_ok(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/x"):
            return httpx.Response(200, content=PNG_BYTES)
        return httpx.Response(302, headers={"Location": "https://127.0.0.1:9/x"})

    sent = transport(redirect_then_ok)
    update = _update()

    asyncio.run(image_callback(update, _context("a", "cat", "samurai")))

    assert len(sent) == 1, "a 3xx must not become a second request"
    assert update.message.photos == []
    assert update.message.replies == ["❌ خطای API: 302"]


@pytest.mark.parametrize("cached", [False, True])
def test_cache_logs_carry_no_prompt_text(
    engine: image_gen.ImageGenEngine,
    transport: _Transport,
    monkeypatch: pytest.MonkeyPatch,
    cached: bool,
) -> None:
    transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    if cached:
        assert asyncio.run(engine.generate(PROMPT, style="anime"))["success"] is True
        monkeypatch.setattr(image_gen, "_last_request", {})
    with structlog.testing.capture_logs() as captured:
        result = asyncio.run(engine.generate(PROMPT, style="anime"))
    assert result["success"] is True
    events = {entry["event"]: entry for entry in captured}
    key = "image_cache_hit" if cached else "image_generated"
    assert key in events, f"expected the {key} event, got {sorted(events)}"
    for entry in captured:
        for value in entry.values():
            assert PROMPT not in str(value), entry
    assert events[key]["prompt_chars"] == len(PROMPT)
    assert events[key]["prompt_sha256_12"] == hashlib.sha256(PROMPT.encode()).hexdigest()[:12]
    assert isinstance(events[key]["prompt_chars"], int)


def test_engine_result_keys_are_the_documented_contract(
    engine: image_gen.ImageGenEngine, transport: _Transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = {"success", "path", "prompt", "style", "size", "error"}

    transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    ok = asyncio.run(engine.generate("first prompt", style="anime"))
    assert set(ok) == expected
    assert ok["path"] is not None and Path(ok["path"]).is_file()

    monkeypatch.setattr(image_gen, "_last_request", {})

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("slow")

    transport(slow)
    timed_out = asyncio.run(engine.generate("second prompt"))
    assert set(timed_out) == expected
    assert timed_out["success"] is False and timed_out["path"] is None

    monkeypatch.setattr(image_gen, "_last_request", {})

    def boom(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("private detail")

    transport(boom)
    failed = asyncio.run(engine.generate("third prompt"))
    assert set(failed) == expected
    assert failed["success"] is False and failed["path"] is None
    assert "private detail" not in str(failed["error"])
    assert failed["error"] == ENGINE_ERROR_TEXT


def test_an_error_result_wins_over_a_stale_path(
    image_callback: Callback,
    engine: image_gen.ImageGenEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An error result must never be delivered as a photo, even beside a path.

    The engine only ever sets one of the two today, so this pins the ordering
    itself: a future branch that reports a failure while a previous file is
    still on disk must not turn into a delivered image.
    """
    stale = tmp_path / "stale.png"
    stale.write_bytes(PNG_BYTES)

    async def failing_generate(*args: object, **kwargs: object) -> dict[str, object]:
        return {
            "success": False,
            "path": str(stale),
            "prompt": PROMPT,
            "style": "realistic",
            "size": "1024x1024",
            "error": ENGINE_ERROR_TEXT,
        }

    monkeypatch.setattr(engine, "generate", failing_generate)
    update = _update()

    asyncio.run(image_callback(update, _context("a", "cat", "samurai")))

    assert update.message.photos == [], "an error result must not be delivered as a photo"
    assert update.message.replies == [ENGINE_ERROR_TEXT]


# -- the rest of the engine's own surface (cache, rate limit, URL, status) ----


def test_cache_hit_is_returned_without_a_second_request(
    engine: image_gen.ImageGenEngine, transport: _Transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    first = asyncio.run(engine.generate(PROMPT, style="anime"))
    monkeypatch.setattr(image_gen, "_last_request", {})
    second = asyncio.run(engine.generate(PROMPT, style="anime"))

    assert len(sent) == 1, "a cache hit must not reach the network"
    assert second["success"] is True
    assert second["path"] == first["path"]


def test_an_expired_cache_entry_is_dropped_and_regenerated(
    engine: image_gen.ImageGenEngine, transport: _Transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    first = asyncio.run(engine.generate(PROMPT, style="anime"))
    key = image_gen._cache_key(PROMPT, "anime", "1024x1024")
    filepath, _ = image_gen._image_cache[key]
    monkeypatch.setitem(image_gen._image_cache, key, (filepath, -1e9))
    monkeypatch.setattr(image_gen, "_last_request", {})

    second = asyncio.run(engine.generate(PROMPT, style="anime"))

    assert len(sent) == 2, "an expired entry must be regenerated, not served"
    assert second["success"] is True
    assert first["path"] is not None


def test_a_cache_entry_whose_file_vanished_is_dropped(
    engine: image_gen.ImageGenEngine, transport: _Transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    first = asyncio.run(engine.generate(PROMPT, style="anime"))
    assert first["path"] is not None
    Path(first["path"]).unlink()
    monkeypatch.setattr(image_gen, "_last_request", {})

    second = asyncio.run(engine.generate(PROMPT, style="anime"))

    assert len(sent) == 2, "a cache entry pointing at a deleted file must not be served"
    assert second["success"] is True


def test_the_rate_limit_refuses_the_second_request_for_one_user(
    engine: image_gen.ImageGenEngine, transport: _Transport
) -> None:
    sent = transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    assert asyncio.run(engine.generate(PROMPT))["success"] is True
    second = asyncio.run(engine.generate(PROMPT, seed=7))

    assert len(sent) == 1, "the second request must be refused before the network"
    assert second["success"] is False
    assert second["path"] is None
    assert second["error"] is not None and "صبر کنید" in second["error"]


def test_the_url_carries_the_style_size_and_seed(
    engine: image_gen.ImageGenEngine, transport: _Transport
) -> None:
    sent = transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    asyncio.run(engine.generate("a cat", style="pixel", size="640x1536", seed=11))

    assert len(sent) == 1
    params = sent[0].url.params
    assert params["width"] == "640" and params["height"] == "1536"
    assert params["seed"] == "11"
    assert params["nologo"] == "true" and params["nofeed"] == "true"
    assert "pixel" not in str(params), "the style suffix belongs in the path, not params"


def test_an_unknown_style_is_sent_without_a_suffix(
    engine: image_gen.ImageGenEngine, transport: _Transport
) -> None:
    sent = transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    asyncio.run(engine.generate("a cat", style="no-such-style"))

    assert len(sent) == 1
    assert "a%20cat?" in str(sent[0].url), "an unknown style must not append ', '"


def test_a_non_x_size_falls_back_to_the_square_default(
    engine: image_gen.ImageGenEngine, transport: _Transport
) -> None:
    sent = transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    asyncio.run(engine.generate("a cat", size="huge"))

    assert sent[0].url.params["width"] == "1024"
    assert sent[0].url.params["height"] == "1024"


def test_list_styles_and_status_report_their_own_counts(
    engine: image_gen.ImageGenEngine, transport: _Transport
) -> None:
    transport(lambda request: httpx.Response(200, content=PNG_BYTES))
    asyncio.run(engine.generate(PROMPT, style="anime"))

    styles = engine.list_styles()
    assert "anime" in styles
    assert all(name in styles for name in image_gen.SIZES)

    status = engine.get_status()
    assert "Image Generation Engine" in status
    assert "تولیدشده: 1" in status, "the generated-image count must appear in the status"
    assert "کش فعال: 1" in status


def test_a_non_200_response_is_an_error_and_writes_nothing(
    engine: image_gen.ImageGenEngine, transport: _Transport, tmp_path: Path
) -> None:
    transport(lambda request: httpx.Response(503, content=b"busy"))
    result = asyncio.run(engine.generate(PROMPT))

    assert result["success"] is False
    assert result["path"] is None
    assert result["error"] == "❌ خطای API: 503"
    assert list((tmp_path / "images").glob("*.png")) == []


def test_a_timeout_is_reported_as_a_timeout(
    engine: image_gen.ImageGenEngine, transport: _Transport
) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("slow")

    transport(slow)
    with structlog.testing.capture_logs() as captured:
        result = asyncio.run(engine.generate(PROMPT))

    assert result["success"] is False
    assert result["error"] is not None and "زمان" in result["error"]
    assert not any(entry["event"] == "image_gen_error" for entry in captured), (
        "a timeout is not an unexpected exception"
    )


def test_engine_refuses_to_follow_redirects_and_validates_every_hop() -> None:
    """A redirect is only safe if the transport re-validates the target."""
    source = textwrap.dedent(inspect.getsource(image_gen.ImageGenEngine.generate))
    assert "follow_redirects=False" in source
    names = {node.id for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Name)}
    assert "SafeAsyncTransport" in names
