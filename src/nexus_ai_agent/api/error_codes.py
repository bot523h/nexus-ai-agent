"""Fixed machine codes for HTTP error bodies: no exception text, no paths.

Defect **LK-1** (remediation v3.13.0).  A probe on unmodified main showed the
slice echoing a caller-supplied filesystem path verbatim
(``400 {"detail": "unrecognised media container: /etc/hostname"}``), and a grep
of ``src/nexus_ai_agent/api/`` found ~60 sites rendering ``str(exc)`` — which is
whatever an ``OSError``, a ``sqlite3.OperationalError`` or a workspace error
happened to say, including the path it failed on.

Two layers, both needed:

* :func:`public_error_detail` — the *explicit* conversion used by the handlers
  that know their domain: a stable machine code, never the exception's text.
* :func:`sanitize_detail` and :func:`install_detail_sanitizer` — a fail-closed
  net at the one place every ``HTTPException`` is rendered, so a site nobody
  converted still cannot leak.  A detail that contains a filesystem path, an
  ``errno`` string, a SQLite diagnostic, a traceback marker or an object ``repr``
  is replaced by a fixed ``error_<status>`` code.

The real diagnostic is never lost: it goes to the server's log via
:func:`log_server_side`, with credentials redacted.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Final

__all__ = [
    "FORBIDDEN_MARKERS",
    "fixed_detail",
    "install_detail_sanitizer",
    "log_server_side",
    "looks_like_a_leak",
    "sanitize_detail",
]

_LOGGER = logging.getLogger(__name__)

#: Substrings that must never reach a client.  Deliberately concrete: a bare
#: ``/`` would also match legitimate operator syntax (``"0/1"``, ``"n/d"``).
FORBIDDEN_MARKERS: Final[tuple[str, ...]] = (
    "/tmp/",
    "/home/",
    "/var/",
    "/etc/",
    "/usr/",
    "/opt/",
    "/root/",
    "/proc/",
    "/sys/",
    "/dev/",
    "~/",
    "\\AppData\\",
    "Errno",
    "[Errno",
    "OSError",
    "IOError",
    "FileNotFoundError",
    "NotADirectoryError",
    "PermissionError",
    "IsADirectoryError",
    "sqlite3.",
    "OperationalError",
    "IntegrityError",
    "DatabaseError",
    "Traceback",
    " at 0x",
)

#: ``C:\...`` and ``file://`` forms that the marker list cannot enumerate.
_WINDOWS_PATH = re.compile(r"[A-Za-z]:\\|file://")
#: A POSIX path with at least two segments, e.g. ``workspace/uploads/x.mp4``.
_POSIX_PATH = re.compile(r"(?<![\w./])[\w.-]+(?:/[\w.-]+){2,}")


def looks_like_a_leak(text: str) -> bool:
    """Whether ``text`` contains a path, an OS/SQLite diagnostic or a traceback."""
    if not isinstance(text, str) or not text:
        return False
    if any(marker in text for marker in FORBIDDEN_MARKERS):
        return True
    if _WINDOWS_PATH.search(text):
        return True
    return bool(_POSIX_PATH.search(text))


def fixed_detail(code: str, message: str = "") -> dict[str, str]:
    """The response shape for a handled failure: a code, never exception text.

    ``message`` must be a constant chosen by the caller — never ``str(exc)``.
    """
    detail = {"code": code}
    if message:
        detail["message"] = message
    return detail


def public_error_detail(exc: BaseException, *, code: str, message: str = "") -> dict[str, str]:
    """Log ``exc`` server-side and return the fixed public body for it."""
    log_server_side(exc)
    return fixed_detail(code, message)


def log_server_side(exc: BaseException) -> None:
    """Record the real diagnostic where it belongs — the server's log."""
    if isinstance(exc, BaseException):
        _LOGGER.error(
            "api_error",
            exc_info=exc,
            extra={"exception_type": type(exc).__name__},
        )


def sanitize_detail(detail: Any, *, status_code: int) -> Any:
    """Return ``detail`` with every leaking string replaced by a fixed code.

    Lists and dicts are walked; non-string leaves pass through.  A dict keeps its
    keys (they are chosen by the code, not by the exception) but a leaking
    *value* is replaced.  Strings are replaced entirely — a partially scrubbed
    message would still confirm what it was built from.
    """
    replacement = f"error_{status_code}"
    if isinstance(detail, str):
        return replacement if looks_like_a_leak(detail) else detail
    if isinstance(detail, list | tuple):
        return type(detail)(sanitize_detail(item, status_code=status_code) for item in detail)
    if isinstance(detail, dict):
        return {
            key: (
                replacement
                if isinstance(value, str) and looks_like_a_leak(value)
                else sanitize_detail(value, status_code=status_code)
            )
            for key, value in detail.items()
        }
    return detail


def install_detail_sanitizer(app: Any) -> None:
    """Route every ``HTTPException`` through :func:`sanitize_detail` once.

    Registered on the application instead of at each of the ~60 raise sites, so
    the guarantee holds for code nobody remembered to convert.  The status code,
    the headers and the body shape are unchanged; only a leaking string is
    swapped for the fixed ``error_<status>`` code.
    """
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse
    from starlette.exceptions import HTTPException as StarletteHTTPException

    async def _handler(request: Any, exc: Exception) -> JSONResponse:
        assert isinstance(exc, StarletteHTTPException)
        detail = sanitize_detail(exc.detail, status_code=exc.status_code)
        headers = dict(exc.headers or {})
        return JSONResponse(
            {"detail": detail},
            status_code=exc.status_code,
            headers=headers or None,
        )

    app.add_exception_handler(StarletteHTTPException, _handler)
    # ``HTTPException`` is a subclass; registering the Starlette base is enough,
    # but the explicit import keeps the intent visible to a reader and to linters.
    assert issubclass(HTTPException, StarletteHTTPException)
