"""L4-1: the L4 certification surface answers fixed codes, never domain text.

Remainder of the ``#382`` residual list (L4-1).  ``main`` had already converted
``GET /readiness`` (``safe_detail("LEDGER_INTEGRITY_ERROR")``), but three places
still interpolated the exception into the body:

* ``GET /surface-contracts`` — ``detail=f"ledger_integrity_error:{exc}"`` (500);
* ``GET /bundles/{id}`` — the same f-string (409);
* ``_raise_http_for_cert_error`` — ``detail=str(exc)`` for 401/403/409/400, where
  the text names the actor, the attempt token and the ledger path.

Each of those now answers ``safe_detail(...)`` and logs the real diagnostic with
``log_api_failure``.  These tests hold both halves: the translation table, and a
source-level guard so the next handler cannot reintroduce the interpolation.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Final

import pytest
from fastapi import HTTPException

from nexus_ai_agent.api import studio_l4_certification_api as cert_api

MODULE: Final[Path] = Path(cert_api.__file__)
SECRET_TEXT: Final[str] = "ghost-actor-4f2c /var/lib/nexus/ledger.sqlite3"


def _domain_errors() -> list[tuple[type[BaseException], int]]:
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        L4CertificationError,
        StaleCertificationAttemptError,
        UnauthenticatedCertificationActorError,
        UnauthorizedCertificationRoleError,
    )

    return [
        (UnauthenticatedCertificationActorError, 401),
        (UnauthorizedCertificationRoleError, 403),
        (StaleCertificationAttemptError, 409),
        (L4CertificationError, 400),
    ]


@pytest.mark.parametrize(("error_type", "status"), _domain_errors())
def test_a_certification_error_never_echoes_its_message(
    error_type: type[BaseException], status: int, caplog: pytest.LogCaptureFixture
) -> None:
    exc = error_type(SECRET_TEXT)
    with pytest.raises(HTTPException) as caught:
        cert_api._raise_http_for_cert_error(exc)
    raised = caught.value
    assert raised.status_code == status
    assert raised.detail == {"code": "INVALID_REQUEST"}, raised.detail
    body = str(raised.detail)
    assert "ghost-actor-4f2c" not in body
    assert "/var/lib/nexus" not in body
    assert "ledger.sqlite3" not in body
    # The real diagnostic is not lost: `log_api_failure` records it with its
    # traceback, and the exception message is part of that traceback.
    assert "ghost-actor-4f2c" in caplog.text


def test_the_two_remaining_f_string_handlers_are_converted() -> None:
    """A source guard: no ``detail=`` may interpolate an exception again."""
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if keyword.arg != "detail":
                continue
            for child in ast.walk(keyword.value):
                if isinstance(child, ast.JoinedStr):
                    rendered = ast.unparse(child)
                    if "exc" in rendered or "err" in rendered:
                        offenders.append(rendered)
                if isinstance(child, ast.Call) and ast.unparse(child.func) == "str":
                    offenders.append(ast.unparse(child))
    assert offenders == [], offenders


def test_every_error_detail_this_module_raises_is_a_fixed_code() -> None:
    """``detail=`` is either a fixed code via ``safe_detail``/``..._ERROR`` or a literal."""
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    suspicious: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if keyword.arg != "detail":
                continue
            value = keyword.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                continue
            rendered = ast.unparse(value)
            if rendered.startswith("safe_detail(") or rendered.startswith("{"):
                continue
            if rendered.endswith("_ERROR") or rendered.endswith("_CODE"):
                continue
            # A field name drawn from a closed set of identifiers is an operator
            # code, not exception text.
            if rendered.startswith("f'invalid_{") or rendered.startswith('f"invalid_{'):
                continue
            suspicious.append(rendered)
    assert suspicious == [], suspicious
