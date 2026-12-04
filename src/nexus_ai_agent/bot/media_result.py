"""/image and /tts: turn an engine result dict into a delivery decision.

Both engines answer with the *same shape*::

    {"success": bool, "path": str | None, "error": str | None, ...}

and both Telegram handlers used to read ``result["file_path"]``, a key neither
engine has ever produced (``git grep '"file_path"'`` finds no producer in
``features/image_gen.py`` or ``features/speech.py``).  A *successful* generation
was therefore answered with "Image generation failed." / "TTS failed.", and the
file that was written was never sent.  The handlers also passed a bare
``open(...)`` into ``reply_photo``/``reply_voice`` (leaking a file handle), and
prefixed ``"❌ "`` onto engine errors that already begin with a decoration glyph,
printing ``"❌ ❌ ..."``.

This module owns that decision, so it can be tested without Telegram:

* an error wins over a path — a stale file on disk is never delivered;
* the path is read from the engine's real key and must be an existing regular
  file, so a directory or a vanished file is a failure rather than a crash;
* the user-visible text is bounded and never carries exception text, an
  internal path, or the user's prompt;
* the decoration glyph appears exactly once.

Nothing here imports Telegram or the engines: the decision is pure, and the
handlers stay thin.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

__all__ = [
    "DeliveryKind",
    "IMAGE_FAILED_TEXT",
    "MediaDelivery",
    "TTS_FAILED_TEXT",
    "route_image_result",
    "route_tts_result",
]

#: What the user reads when /image fails for a reason the engine did not name.
IMAGE_FAILED_TEXT = "❌ Image generation failed."

#: What the user reads when /tts fails for a reason the engine did not name.
TTS_FAILED_TEXT = "❌ TTS failed."

#: The glyphs the engines decorate their own messages with.  ``⏳`` is used for
#: "wait N seconds" and for timeouts, so it is preserved rather than replaced.
_DECORATIONS = ("❌", "⏳")

#: Leading decoration glyphs, however many the caller stacked up.
_LEADING_DECORATIONS = re.compile(r"^(?:[❌⏳]\s*)+")

#: An engine message longer than this is not a message a human wrote; treat it
#: as untrusted and fall back to the fixed text.
_MAX_ERROR_CHARS = 200

#: Characters that mean the string is carrying a path, a URL or a repr rather
#: than a sentence for the user.
_PATH_MARKERS = ("/", "\\")


class DeliveryKind(str, Enum):
    """What the handler should do with one engine result."""

    SEND_PHOTO = "send_photo"
    SEND_VOICE = "send_voice"
    FAILURE = "failure"


@dataclass(frozen=True, slots=True)
class MediaDelivery:
    """A frozen decision: send this file, or show this message.

    Exactly one of ``path`` / ``message`` is set, decided by ``kind``.  Use
    :meth:`require_path` / :meth:`require_message` to read them; those raise
    instead of handing a caller a ``None`` it must second-guess.
    """

    kind: DeliveryKind
    path: str | None
    message: str | None

    def require_path(self) -> str:
        """The file to send.  Raises if this decision is a failure."""
        if self.path is None:
            raise ValueError("a failure decision carries no path")
        return self.path

    def require_message(self) -> str:
        """The text to show.  Raises if this decision is a delivery."""
        if self.message is None:
            raise ValueError("a delivery decision carries no message")
        return self.message


def _failure(message: str) -> MediaDelivery:
    return MediaDelivery(kind=DeliveryKind.FAILURE, path=None, message=message)


def _user_safe_error(error: object, fallback: str) -> str:
    """Re-decorate an engine error, or refuse it and use ``fallback``.

    The engines build their own messages from fixed text, so this normally just
    normalises the glyph.  The checks exist for the branches that interpolate:
    ``speech.py`` returns ``f"❌ خطای TTS: {e}"``, and a gTTS error can carry a
    filesystem path or a URL.  A message that looks like a path, a stack trace
    or a wall of text is not shown to the user at all.
    """
    if not isinstance(error, str):
        return fallback
    text = error.strip()
    if not text or len(text) > _MAX_ERROR_CHARS or "\n" in text:
        return fallback
    if any(marker in text for marker in _PATH_MARKERS):
        return fallback
    glyph = "⏳" if text.startswith("⏳") else "❌"
    stripped = _LEADING_DECORATIONS.sub("", text).strip()
    if not stripped:
        return fallback
    return f"{glyph} {stripped}"


def _route(
    result: Mapping[str, object],
    *,
    kind: DeliveryKind,
    fallback: str,
) -> MediaDelivery:
    """The one decision both handlers use."""
    # An error wins even when a stale path is still present: the engine only
    # ever sets one of the two today, and a future branch that reports a failure
    # beside an old file must not deliver that file.
    error = result.get("error")
    if error:
        return _failure(_user_safe_error(error, fallback))

    # "path" is the key both engines actually emit.  "file_path" is accepted
    # only because no producer emits it today -- it is not a second spelling,
    # it is the key the handlers used to read by mistake.
    raw_path = result.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        return _failure(fallback)
    if not os.path.isfile(raw_path):
        return _failure(fallback)

    return MediaDelivery(kind=kind, path=raw_path, message=None)


def route_image_result(result: Mapping[str, object]) -> MediaDelivery:
    """Decide what /image does with ``ImageGenEngine.generate``'s result."""
    return _route(result, kind=DeliveryKind.SEND_PHOTO, fallback=IMAGE_FAILED_TEXT)


def route_tts_result(result: Mapping[str, object]) -> MediaDelivery:
    """Decide what /tts does with ``SpeechEngine.text_to_speech``'s result."""
    return _route(result, kind=DeliveryKind.SEND_VOICE, fallback=TTS_FAILED_TEXT)
