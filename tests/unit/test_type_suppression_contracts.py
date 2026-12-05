"""TY-1: a suppression must say *what* it suppresses, and strictness must hold.

Defect **TY-1** (remediation v3.13.0).  Two residues:

* bare suppressions — ``import psutil  # type: ignore`` with no error code, so
  a *different* error introduced later at the same line would be silently
  swallowed.

The AF-1 wrapper's own annotation residue was fixed on this branch and then
superseded: ``main`` already ships ``api/auth_first_route.py`` with the same
correction (see the register).  This module pins the part that is still only
here: no bare suppression anywhere in ``src/``.  It reads files; it never
imports the modules it scans.
"""

from __future__ import annotations

import re
from pathlib import Path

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
