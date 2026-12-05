"""Fixed machine codes for error responses; the real exception stays server-side (G4 / LK-1).

An HTTP body is not a log.  A ``detail`` that interpolates ``str(exc)`` hands the
caller a filesystem path, an ``Errno``, a SQLite complaint or an internal
invariant name -- enough to map the host and to probe for existence without ever
being authorised to.  The rule this module makes easy is:

* the *body* carries a fixed, documented machine code (and nothing derived from
  the exception);
* the *log* carries the exception, with its traceback, server-side, at ERROR.

:func:`log_api_failure` is called from inside the ``except`` block, which is what
lets :meth:`logging.Logger.exception` attach the active traceback; passing the
exception object explicitly keeps the call honest even when a caller logs outside
the block.
"""

from __future__ import annotations

import logging
from typing import Final

__all__ = ["FIXED_CODES", "log_api_failure", "safe_detail"]

_LOGGER: Final[logging.Logger] = logging.getLogger("nexus_ai_agent.api.errors")

#: Documented codes an error body may carry.  Adding one is an API change.
FIXED_CODES: Final[frozenset[str]] = frozenset(
    {
        "INVALID_REQUEST",
        "INVALID_OPERATION",
        "INVALID_CLIP",
        "INVALID_SPAN",
        "INVALID_ACTOR_BINDING_CONFIGURATION",
        "REPLAY_ERROR",
        "CANARY_CONFIGURATION_ERROR",
        "LEDGER_INTEGRITY_ERROR",
        "GOLDEN_PIPELINE_FAILED",
        "TRIM_ERROR",
        "VIDEO_URL_REJECTED",
    }
)


def log_api_failure(code: str, exc: BaseException) -> None:
    """Record the real exception server-side, keyed by the code the caller sees."""
    _LOGGER.error("api failure %s: %s", code, type(exc).__name__, exc_info=exc)


def safe_detail(code: str) -> dict[str, str]:
    """The body shape every fixed-code failure uses.

    A ``dict`` rather than a bare string, so a caller can branch on ``code``
    without matching prose, and so a future field (a correlation id, say) can be
    added without changing the meaning of the string.
    """
    if code not in FIXED_CODES:  # pragma: no cover - a programming error
        raise ValueError(f"undocumented error code {code!r}")
    return {"code": code}
