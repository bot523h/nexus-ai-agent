"""``bot/media_result``: the decision both media handlers share.

Every case drives the real function with a real ``dict`` and, where a file is
involved, a real file under ``tmp_path`` -- no stand-ins.  The interesting ones
are the shapes the handlers used to get wrong: a success whose path the handler
could not see, an error sitting next to a stale file, a path that is a directory
or has vanished, and an engine message that carries something it should not.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.bot.media_result import (
    IMAGE_FAILED_TEXT,
    TTS_FAILED_TEXT,
    DeliveryKind,
    MediaDelivery,
    route_image_result,
    route_tts_result,
)


def _png(tmp_path: Path, name: str = "img.png") -> Path:
    target = tmp_path / name
    target.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
    return target


def _image_success(path: Path, prompt: str = "a cat samurai") -> dict[str, Any]:
    """Exactly the dict ``ImageGenEngine.generate`` returns on success."""
    return {
        "success": True,
        "path": str(path),
        "prompt": prompt,
        "style": "realistic",
        "size": "1024x1024",
        "error": None,
    }


# -- the decision surface ----------------------------------------------------


def test_a_successful_image_is_sent_from_the_engine_path_key(tmp_path: Path) -> None:
    target = _png(tmp_path)

    decision = route_image_result(_image_success(target))

    assert decision.kind is DeliveryKind.SEND_PHOTO
    assert decision.require_path() == str(target)
    assert decision.message is None


def test_a_successful_tts_is_sent_as_voice(tmp_path: Path) -> None:
    target = tmp_path / "speech.mp3"
    target.write_bytes(b"ID3" + b"0" * 16)

    decision = route_tts_result({"success": True, "path": str(target), "lang": "en", "error": None})

    assert decision.kind is DeliveryKind.SEND_VOICE
    assert decision.require_path() == str(target)


def test_the_kind_differs_between_the_two_handlers(tmp_path: Path) -> None:
    """The same file routes to photo for /image and voice for /tts."""
    target = _png(tmp_path)
    result = {"success": True, "path": str(target), "error": None}

    assert route_image_result(result).kind is DeliveryKind.SEND_PHOTO
    assert route_tts_result(result).kind is DeliveryKind.SEND_VOICE


@pytest.mark.parametrize("result", [{}, {"path": None}, {"path": ""}, {"path": 42}])
def test_a_result_without_a_usable_path_is_a_failure(result: dict[str, Any]) -> None:
    decision = route_image_result(result)

    assert decision.kind is DeliveryKind.FAILURE
    assert decision.require_message() == IMAGE_FAILED_TEXT
    assert decision.path is None


def test_the_legacy_file_path_key_is_not_read(tmp_path: Path) -> None:
    """No producer emits ``file_path``; if one ever did, it needs its own proof.

    Reading it again is precisely the defect, so the decision must ignore it and
    report the fixed failure text rather than sending a file it cannot vouch for.
    """
    target = _png(tmp_path)

    decision = route_image_result({"success": True, "file_path": str(target), "error": None})

    assert decision.kind is DeliveryKind.FAILURE
    assert decision.require_message() == IMAGE_FAILED_TEXT


def test_a_missing_file_is_a_failure(tmp_path: Path) -> None:
    absent = tmp_path / "never_written.png"

    decision = route_image_result(_image_success(absent))

    assert decision.kind is DeliveryKind.FAILURE
    assert decision.require_message() == IMAGE_FAILED_TEXT


def test_a_directory_is_not_a_deliverable(tmp_path: Path) -> None:
    directory = tmp_path / "images"
    directory.mkdir()

    decision = route_image_result(_image_success(directory))

    assert decision.kind is DeliveryKind.FAILURE


def test_a_symlink_to_a_real_file_is_deliverable(tmp_path: Path) -> None:
    target = _png(tmp_path)
    link = tmp_path / "link.png"
    os.symlink(target, link)

    assert route_image_result(_image_success(link)).kind is DeliveryKind.SEND_PHOTO


def test_a_dangling_symlink_is_a_failure(tmp_path: Path) -> None:
    link = tmp_path / "dangling.png"
    os.symlink(tmp_path / "gone.png", link)

    assert route_image_result(_image_success(link)).kind is DeliveryKind.FAILURE


# -- an error wins, even beside a stale path ---------------------------------


def test_an_error_wins_over_a_stale_path(tmp_path: Path) -> None:
    """The file exists, but the engine reported a failure: never deliver it."""
    stale = _png(tmp_path, "stale.png")
    result = {**_image_success(stale), "success": False, "error": "❌ خطای API: 503"}

    decision = route_image_result(result)

    assert decision.kind is DeliveryKind.FAILURE
    assert decision.path is None
    assert decision.require_message() == "❌ خطای API: 503"


def test_the_rate_limit_message_keeps_its_own_decorations(tmp_path: Path) -> None:
    result = {"success": False, "path": None, "error": "⏳ لطفاً 30 ثانیه صبر کنید."}

    assert route_image_result(result).require_message() == "⏳ لطفاً 30 ثانیه صبر کنید."


def test_a_timeout_message_keeps_the_hourglass(tmp_path: Path) -> None:
    result = {"success": False, "path": None, "error": "⏳ زمان تولید عکس به پایان رسید."}

    assert route_image_result(result).require_message().startswith("⏳ ")


# -- the doubled glyph -------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("❌ خطای TTS: boom", "❌ خطای TTS: boom"),
        ("خطای TTS: boom", "❌ خطای TTS: boom"),
        ("❌ ❌ خطای TTS: boom", "❌ خطای TTS: boom"),
        ("❌❌خطای TTS: boom", "❌ خطای TTS: boom"),
        ("  ❌   spaced  ", "❌ spaced"),
        ("⏳ ❌ mixed", "⏳ mixed"),
    ],
)
def test_the_glyph_appears_exactly_once(raw: str, expected: str) -> None:
    assert route_tts_result({"error": raw}).require_message() == expected


def test_the_gtts_install_hint_keeps_its_single_glyph() -> None:
    """The real not-installed message from ``speech.py``."""
    result = {"success": False, "path": None, "error": "❌ gTTS نصب نشده. اجرا: pip install gTTS"}

    message = route_tts_result(result).require_message()

    assert message == "❌ gTTS نصب نشده. اجرا: pip install gTTS"
    assert message.count("❌") == 1


# -- what must never reach the user -----------------------------------------


@pytest.mark.parametrize(
    "leaky",
    [
        "❌ خطای TTS: [Errno 2] No such file: '/srv/app/data/tts/x.mp3'",
        "❌ خطای TTS: https://internal.example/v1/tts failed",
        '❌ Traceback (most recent call last):\n  File "x.py"',
        "❌ " + "x" * 500,
        "   ",
        "❌",
    ],
    ids=["posix-path", "url", "traceback", "too-long", "blank", "glyph-only"],
)
def test_an_untrustworthy_engine_message_becomes_the_fixed_text(leaky: str) -> None:
    decision = route_tts_result({"success": False, "path": None, "error": leaky})

    assert decision.require_message() == TTS_FAILED_TEXT


@pytest.mark.parametrize("error", [None, 0, "", False, [], {}])
def test_a_falsy_error_is_not_an_error(error: object) -> None:
    """``{"error": ""}`` beside a real path is a success, not a failure."""
    decision = route_image_result({"success": True, "path": None, "error": error})

    # No path here, so it fails -- but because there is no file, not because of
    # the empty error value (which is why the message is the fixed one).
    assert decision.require_message() == IMAGE_FAILED_TEXT


# -- the dataclass contract --------------------------------------------------


def test_require_path_raises_on_a_failure() -> None:
    decision = route_image_result({})

    with pytest.raises(ValueError, match="carries no path"):
        decision.require_path()


def test_require_message_raises_on_a_delivery(tmp_path: Path) -> None:
    decision = route_image_result(_image_success(_png(tmp_path)))

    with pytest.raises(ValueError, match="carries no message"):
        decision.require_message()


def test_the_decision_is_frozen() -> None:
    """A caller cannot mutate a decision after it was made."""
    decision = route_image_result({})

    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.kind = DeliveryKind.SEND_PHOTO  # type: ignore[misc]


def test_delivery_kind_is_a_string_enum() -> None:
    """``class X(str, Enum)`` keeps these usable as plain strings (3.10-safe).

    Compared through ``.value``: the member is a ``str`` subclass, so it
    compares equal to the plain string, and stating it this way avoids mypy's
    non-overlapping-equality check on the member's own literal type.
    ``str(member)`` is NOT the value on 3.11 -- it renders as
    ``"DeliveryKind.SEND_PHOTO"`` -- which is exactly why the enum must be
    passed around as the enum and only unwrapped at the edge.
    """
    assert DeliveryKind.SEND_PHOTO.value == "send_photo"
    assert DeliveryKind.SEND_PHOTO == DeliveryKind("send_photo")
    assert isinstance(DeliveryKind.FAILURE, str)
    assert isinstance(route_image_result({}), MediaDelivery)


def test_both_fixed_texts_carry_exactly_one_glyph() -> None:
    assert IMAGE_FAILED_TEXT == "❌ Image generation failed."
    assert TTS_FAILED_TEXT == "❌ TTS failed."
    assert IMAGE_FAILED_TEXT.count("❌") == 1
    assert TTS_FAILED_TEXT.count("❌") == 1


@pytest.mark.parametrize("error", [5, 3.5, ["boom"], {"detail": "boom"}, object()])
def test_a_non_string_error_becomes_the_fixed_text(error: object) -> None:
    """A truthy non-``str`` error must not be formatted into the reply.

    ``f"❌ {error}"`` would print a repr -- for an exception object that is the
    exception text, which is exactly what must not reach the user.
    """
    decision = route_image_result({"success": False, "path": None, "error": error})

    assert decision.require_message() == IMAGE_FAILED_TEXT


def test_a_non_string_error_with_a_real_path_still_fails(tmp_path: Path) -> None:
    target = _png(tmp_path)

    decision = route_tts_result({"success": False, "path": str(target), "error": 7})

    assert decision.kind is DeliveryKind.FAILURE
    assert decision.path is None


def test_an_empty_path_is_refused_before_any_filesystem_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The empty-path check is a guard, not a redundant pre-check.

    ``os.path.isfile("")`` happens to be False, so a test that only asserted the
    outcome let a mutant that dropped the guard survive: the module still
    answered "failure", just for a different reason.  What must hold is that an
    empty path never reaches the filesystem at all -- otherwise a caller that
    supplies an empty string gets an ``os.stat`` against the process CWD.
    """
    calls: list[object] = []

    def refuse(path: object) -> bool:
        calls.append(path)
        raise AssertionError(f"os.path.isfile reached with {path!r}")

    monkeypatch.setattr(os.path, "isfile", refuse)

    decision = route_image_result({"success": True, "path": "", "error": None})

    assert calls == [], "an empty path must be refused before os.path.isfile"
    assert decision.kind is DeliveryKind.FAILURE
    assert decision.require_message() == IMAGE_FAILED_TEXT
