"""TY-1: a suppression must say *what* it suppresses, and strictness must hold.

Defect **TY-1** (remediation v3.13.0).  Two residues:

* the ``mypy --strict`` residue — ``AuthFirstRoute.get_route_handler`` was
  annotated with a return type its supertype does not accept, so the new AF-1
  mechanism itself did not type-check, and the principal-surface authenticator
  (which returns the session it resolved) was rejected by the ``Authenticator``
  alias;
* bare suppressions — ``import psutil  # type: ignore`` with no error code, so
  a *different* error introduced later at the same line would be silently
  swallowed.

This module pins the resulting invariants over the shipped source tree.  It
reads files; it never imports the modules it scans.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "nexus_ai_agent"
BARE_NOQA = re.compile(r"#\s*noqa\s*$")
BARE_TYPE_IGNORE = re.compile(r"#\s*type:\s*ignore\s*$")
CODED_TYPE_IGNORE = re.compile(r"#\s*type:\s*ignore\[[a-z-]+(?:,\s*[a-z-]+)*\]")
CODED_NOQA = re.compile(r"#\s*noqa:\s*[A-Z]+[0-9]+")


def _python_files() -> list[Path]:
    files = sorted(path for path in SRC.rglob("*.py") if "__pycache__" not in path.parts)
    assert len(files) > 100, f"source tree looks wrong: {len(files)} files"
    return files


def test_no_python_file_carries_a_bare_noqa() -> None:
    offenders = []
    for path in _python_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if BARE_NOQA.search(line):
                offenders.append(f"{path.relative_to(SRC.parent)}:{number}")
    assert offenders == []


def test_no_python_file_carries_a_bare_type_ignore() -> None:
    offenders = []
    for path in _python_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if BARE_TYPE_IGNORE.search(line):
                offenders.append(f"{path.relative_to(SRC.parent)}:{number}")
    assert offenders == []


def test_every_suppression_the_tree_keeps_carries_its_code() -> None:
    """A one-way ratchet: the counts may only ever be *coded*, never bare."""
    coded_noqa = 0
    coded_ignores = 0
    for path in _python_files():
        text = path.read_text(encoding="utf-8")
        coded_noqa += len(CODED_NOQA.findall(text))
        coded_ignores += len(CODED_TYPE_IGNORE.findall(text))
    assert coded_noqa > 0, "the tree lost its noqa markers entirely; scan is broken"
    assert coded_ignores >= 2, (
        "the two psutil imports must keep a coded suppression",
        coded_ignores,
    )


def test_the_route_handler_override_declares_the_coroutine_return_type() -> None:
    """The AF-1 wrapper is annotated with what ``APIRoute`` actually returns."""
    source = (SRC / "api" / "auth_first.py").read_text(encoding="utf-8")
    module = ast.parse(source)
    route = next(
        node
        for node in ast.walk(module)
        if isinstance(node, ast.ClassDef) and node.name == "AuthFirstRoute"
    )
    handler = next(
        node
        for node in route.body
        if isinstance(node, ast.FunctionDef) and node.name == "get_route_handler"
    )
    annotation = ast.unparse(handler.returns) if handler.returns is not None else ""
    assert annotation == "_RouteHandler", annotation
    assert "Coroutine[Any, Any, Response]" in source
    assert "redundant-cast" not in source  # the cast was removed, not blanket-suppressed


def test_the_authenticator_alias_accepts_a_resolved_session() -> None:
    """The principal surface returns a session; the alias must not forbid it."""
    source = (SRC / "api" / "auth_first.py").read_text(encoding="utf-8")
    assert "Authenticator = Callable[[Request], object]" in source
    assert "Callable[[Request], None | Awaitable[None]]" not in source


@pytest.mark.parametrize("module", ["api/auth_first.py", "api/error_codes.py"])
def test_the_new_modules_are_fully_annotated(module: str) -> None:
    """Every function in the new AF-1/LK-1 modules declares both types."""
    tree = ast.parse((SRC / module).read_text(encoding="utf-8"))
    missing = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name != "__init__"
        and (
            node.returns is None
            or any(
                arg.annotation is None for arg in node.args.args if arg.arg not in {"self", "cls"}
            )
        )
    ]
    assert missing == []
