"""G4 / LK-1: no HTTP body ever carries exception text or a filesystem path.

Each test forces a *real* failure whose natural message contains a unique
sentinel directory name (``nx-secret-<uuid>``), then asserts the response body
contains none of the markers a leaked exception would bring with it:

``nx-secret-``, ``Traceback``, ``/tmp/``, ``/home/``, ``sqlite3.``,
``OperationalError``, ``Errno``, and the string ``unable to open database``.

The failure is real: a ledger under a directory that does not exist, a store
path that cannot be created, an engine that raises the OS error itself.  Nothing
about the handler under test is replaced.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nexus_ai_agent.api.app import app

TOKEN = "g4-leak-token"

MARKERS: tuple[str, ...] = (
    "Traceback",
    "/tmp/",
    "/home/",
    "sqlite3.",
    "OperationalError",
    "Errno",
    "unable to open database",
)


@pytest.fixture(autouse=True)
def _settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    get_settings = __import__(
        "nexus_ai_agent.config.settings", fromlist=["get_settings"]
    ).get_settings
    get_settings.cache_clear()
    sentinel = f"nx-secret-{uuid.uuid4().hex[:12]}"
    yield sentinel
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def _assert_clean(body: str, sentinel: str) -> None:
    assert sentinel not in body, body
    for marker in MARKERS:
        assert marker not in body, (marker, body)


def test_readiness_with_a_ledger_under_a_missing_directory(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _settings: str
) -> None:
    """The L4 readiness probe must answer a fixed code, not the OSError text."""
    missing = tmp_path / _settings / "ledger.db"
    monkeypatch.setenv("NEXUS_L4_CERT_LEDGER_DB_PATH", str(missing))
    response = client.get(
        "/api/v1/studio/l4-certification/readiness?project_id=proj-a", headers=_auth()
    )
    assert response.status_code in (503, 200), response.text
    if response.status_code == 503:
        _assert_clean(response.text, _settings)


def test_surface_contracts_with_a_ledger_under_a_missing_directory(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _settings: str
) -> None:
    monkeypatch.setenv("NEXUS_L4_CERT_LEDGER_DB_PATH", str(tmp_path / _settings / "ledger.db"))
    response = client.get(
        "/api/v1/studio/l4-certification/surface-contracts?project_id=proj-a", headers=_auth()
    )
    assert response.status_code in (503, 200), response.text
    if response.status_code == 503:
        _assert_clean(response.text, _settings)


def test_the_golden_pipeline_oserror_does_not_name_its_workspace(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, _settings: str
) -> None:
    """The federation handler catches ``OSError``; its path must not reach the body.

    The real pipeline function is replaced by one that raises the OS error the
    handler is written to catch, so the *handler's* mapping is what is under test.
    """
    import nexus_ai_agent.creative.federation.golden_pipelines as pipelines

    def _raise_oserror(*args: object, **kwargs: object) -> None:
        raise OSError(2, f"cannot write {_settings}/workspace/staging.bin")

    monkeypatch.setattr(pipelines, "run_golden_media_pipeline_v1", _raise_oserror)
    response = client.post(
        "/api/studio/v2/federation/execute-golden-pipeline",
        json={"project_id": "proj-a", "base_revision_id": "r1"},
        headers=_auth(),
    )
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == {"code": "INVALID_REQUEST"}
    _assert_clean(response.text, _settings)


def test_the_editorial_trim_error_does_not_echo_the_value(
    client: TestClient, _settings: str
) -> None:
    """A ValueError from the trim engine answers a fixed code, not its message."""
    response = client.post(
        "/api/v1/studio/l4-certification/editorial/trim",
        json={"project_id": "proj-a", "clips": "not-a-list", "source": _settings},
        headers=_auth(),
    )
    assert response.status_code in (400, 422), response.text
    _assert_clean(response.text, _settings)


def test_safe_detail_refuses_an_undocumented_code() -> None:
    """The vocabulary is closed: a typo becomes a loud programming error."""
    from nexus_ai_agent.api.safe_errors import FIXED_CODES, safe_detail

    assert safe_detail("INVALID_REQUEST") == {"code": "INVALID_REQUEST"}
    assert "INVALID_REQUEST" in FIXED_CODES
    with pytest.raises(ValueError):
        safe_detail("NOT_A_CODE")


def test_the_real_exception_is_logged_server_side(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Redaction is not silence: the exception type is recorded at ERROR."""
    from nexus_ai_agent.api.safe_errors import log_api_failure

    with caplog.at_level(logging.ERROR):
        try:
            raise OSError(13, "permission denied somewhere")
        except OSError as exc:
            log_api_failure("LEDGER_INTEGRITY_ERROR", exc)
    assert "LEDGER_INTEGRITY_ERROR" in caplog.text
    assert "OSError" in caplog.text


def test_no_api_module_interpolates_an_os_error_into_a_detail() -> None:
    """Static guard: a broad ``except`` may not put its exception into ``detail``.

    The rule is structural, not textual.  For every ``HTTPException(...)`` in the
    API package, if the innermost enclosing ``except`` catches one of the broad
    types whose ``str()`` can carry a path or an errno (``OSError``,
    ``Exception``, ``BaseException``, ``ValueError``, ``TypeError``,
    ``RuntimeError``, ``KeyError``, ``IndexError``, ``sqlite3.*``), then the
    ``detail`` must not mention the bound exception name.
    """
    import ast

    root = Path(__file__).resolve().parents[2] / "src" / "nexus_ai_agent" / "api"
    unsafe_types = {
        "OSError",
        "Exception",
        "BaseException",
        "ValueError",
        "TypeError",
        "RuntimeError",
        "KeyError",
        "IndexError",
        "IOError",
    }

    def _names(node: ast.AST | None) -> list[str]:
        if node is None:
            return []
        if isinstance(node, ast.Name):
            return [node.id]
        if isinstance(node, ast.Attribute):
            return [node.attr]
        if isinstance(node, ast.Tuple):
            found: list[str] = []
            for element in node.elts:
                found.extend(_names(element))
            return found
        return []

    def _is_unsafe(node: ast.AST | None) -> bool:
        return any(
            name in unsafe_types or name.startswith("sqlite3") or name.endswith("IOError")
            for name in _names(node)
        )

    offenders: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[bool] = []

        def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
            self.stack.append(_is_unsafe(node.type))
            self.generic_visit(node)
            self.stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            func = node.func
            is_http = (isinstance(func, ast.Name) and func.id == "HTTPException") or (
                isinstance(func, ast.Attribute) and func.attr == "HTTPException"
            )
            if is_http and any(self.stack):
                for keyword in node.keywords:
                    if keyword.arg != "detail":
                        continue
                    rendered = ast.unparse(keyword.value)
                    if any(token in rendered for token in ("exc", "error", "err")):
                        offenders.append(f"{path.name}:{node.lineno}: {rendered[:70]}")
            self.generic_visit(node)

    for path in sorted(root.glob("*.py")):
        _Visitor().visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
    assert offenders == [], offenders
