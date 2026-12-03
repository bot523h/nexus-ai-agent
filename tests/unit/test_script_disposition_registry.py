"""Bijective (1:1) alignment gate between `scripts/*` and `SCRIPT_DISPOSITION_REGISTRY.md`."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
DISPOSITION_REGISTRY = REPO_ROOT / "docs" / "engineering" / "SCRIPT_DISPOSITION_REGISTRY.md"

_TABLE_SCRIPT_RE = re.compile(
    r"^\|\s*`(?:scripts/)?([A-Za-z0-9_.-]+\.(?:py|sh))`\s*\|",
    flags=re.MULTILINE,
)


def test_script_disposition_registry_bijective_alignment() -> None:
    """Every `scripts/*.{py,sh}` file must have a unique 1:1 entry in the disposition registry."""
    assert SCRIPTS_DIR.is_dir()
    assert DISPOSITION_REGISTRY.is_file()

    disk_scripts = sorted(
        p.name
        for p in SCRIPTS_DIR.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix in {".py", ".sh"}
    )
    registry_text = DISPOSITION_REGISTRY.read_text(encoding="utf-8")
    registered_rows = _TABLE_SCRIPT_RE.findall(registry_text)

    registered_set = set(registered_rows)
    disk_set = set(disk_scripts)

    orphan_scripts = sorted(disk_set - registered_set)
    ghost_entries = sorted(registered_set - disk_set)
    duplicate_entries = sorted(name for name in registered_set if registered_rows.count(name) > 1)

    assert orphan_scripts == [], (
        f"Orphan scripts on disk missing from SCRIPT_DISPOSITION_REGISTRY.md: {orphan_scripts}"
    )
    assert ghost_entries == [], (
        f"Ghost entries in SCRIPT_DISPOSITION_REGISTRY.md missing from disk: {ghost_entries}"
    )
    assert duplicate_entries == [], (
        f"Duplicate script dispositions in SCRIPT_DISPOSITION_REGISTRY.md: {duplicate_entries}"
    )
    assert len(registered_rows) == len(disk_scripts)
