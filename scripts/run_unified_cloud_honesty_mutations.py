#!/usr/bin/env python3
"""Run isolated, deterministic storage mutants without editing the checkout."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src/nexus_ai_agent/storage/unified_cloud.py"
TESTS = ["tests/unit/storage/test_unified_cloud_honesty.py", "tests/unit/test_unified_cloud.py"]
MUTANTS = [
    ("UC01", '"internxt": False,', '"internxt": True,'),
    ("UC02", '"mega": True,', '"mega": False,'),
    (
        "UC03",
        (
            "if not provider.is_configured() or not self._READBACK_CAPABILITIES.get(\n"
            "                provider.name, False\n            ):"
        ),
        "if not provider.is_configured():",
    ),
    (
        "UC04",
        "if (size, digest) != (read_size, read_digest) or (size, digest) != (",
        "if (size, digest) != (size, digest) or (size, digest) != (",
    ),
    (
        "UC05",
        (
            "or (size, digest) != (\n                    final_size,\n"
            "                    final_digest,\n                )"
        ),
        (
            "or (size, digest) != (\n                    size,\n"
            "                    digest,\n                )"
        ),
    ),
    (
        "UC06",
        "await provider.download(remote_key=key, local_path=readback)",
        "readback.write_bytes(local_path.read_bytes())",
    ),
    (
        "UC07",
        '"sha256": digest,\n                "verified": True,',
        '"sha256": "invalid",\n                "verified": True,',
    ),
    (
        "UC08",
        '"sha256": digest,\n                "verified": True,',
        '"sha256": digest,\n                "verified": False,',
    ),
    ("UC09", '"state": "VERIFIED",', '"state": "PENDING",'),
    ("UC10", '"state": "WRITTEN_UNVERIFIED",', '"state": "VERIFIED",'),
    ("UC11", "p.name == provider and p.is_configured()", "p.is_configured()"),
    (
        "UC12",
        "if expected_size is not None and size != expected_size:",
        "if False and expected_size is not None and size != expected_size:",
    ),
    (
        "UC13",
        "if expected_sha256 is not None and digest != expected_sha256:",
        "if False and expected_sha256 is not None and digest != expected_sha256:",
    ),
    ("UC14", 'staged = Path(directory) / "payload"', "staged = local_path"),
    ("UC15", "async with lock:", "if lock:"),
    (
        "UC16",
        "provider and (expected_size is not None or expected_sha256 is not None)",
        "not provider or (expected_size is not None or expected_sha256 is not None)",
    ),
    (
        "UC17",
        (
            "if resp.status_code != 200:\n"
            '            raise StorageError(f"Dropbox upload failed: {resp.status_code}")'
        ),
        'if False:\n            raise StorageError(f"Dropbox upload failed: {resp.status_code}")',
    ),
    (
        "UC18",
        (
            "if (\n            not isinstance(metadata, dict)\n"
            '            or not isinstance(metadata.get("id"), str)\n'
            '            or not metadata["id"]\n'
            '            or metadata.get("path_lower") != _nexus_path(remote_key).lower()\n'
            "        ):"
        ),
        "if False:",
    ),
]


def main() -> int:
    original = SOURCE.read_bytes()
    before = hashlib.sha256(original).hexdigest()
    text = original.decode("utf-8")
    for mutant_id, old, _new in MUTANTS:
        if text.count(old) != 1:
            print(f"{mutant_id} INVALID anchor count={text.count(old)}")
            return 2
    with tempfile.TemporaryDirectory(prefix="nagar-mutants-") as folder:
        copied_src = Path(folder) / "src"
        shutil.copytree(
            ROOT / "src/nexus_ai_agent",
            copied_src / "nexus_ai_agent",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        target = copied_src / "nexus_ai_agent/storage/unified_cloud.py"
        env = os.environ.copy()
        env["PYTHONPATH"] = str(copied_src)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *TESTS, "--tb=no"]
        baseline = subprocess.run(
            cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120
        )
        if baseline.returncode:
            print(f"BASELINE FAIL exit={baseline.returncode}\n{baseline.stdout}")
            return 2
        killed = 0
        for mutant_id, old, new in MUTANTS:
            target.write_text(text.replace(old, new, 1), encoding="utf-8")
            run = subprocess.run(
                cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120
            )
            status = (
                "KILLED"
                if run.returncode == 1 and " failed" in run.stdout
                else ("SURVIVED" if run.returncode == 0 else "INVALID")
            )
            killed += status == "KILLED"
            summary = run.stdout.strip().splitlines()[-1] if run.stdout.strip() else "no output"
            print(f"{mutant_id} {status} exit={run.returncode} {summary}")
    after = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    print(
        f"killed={killed}/{len(MUTANTS)} source_sha256_before={before} source_sha256_after={after}"
    )
    return 0 if killed == len(MUTANTS) and before == after else 1


if __name__ == "__main__":
    raise SystemExit(main())
