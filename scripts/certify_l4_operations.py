#!/usr/bin/env python
"""Record real L4 evidence for the fifteen certified operations.

This is the recording harness the registry policy talks about: it runs the
golden certification (W0+W1+W2+W3 over real on-disk media), verifies every
sealed proof, and *then* appends the observed evidence blocks to
``docs/audits/OPERATION_PROOF_REGISTRY.json``.

What it records, and what it deliberately does not
--------------------------------------------------
A sealed proof carries three evidence blocks. This harness files the two it can
honestly observe in a sandbox run:

* ``runtime_execution`` — the job, attempt, queue and publish engines;
* ``artifact_evidence`` — the published path, its SHA-256 and its size.

It does **not** file ``production_like``: that kind is the ladder's L4 gate (a
production-like deployment measurement), and claiming it from a CI run is
exactly the unsourced claim ``truth.L4_UNAVAILABLE_REASON`` exists to prevent.
The result is an honest L3 promotion, never a fabricated L4.

Usage::

    python scripts/certify_l4_operations.py                 # record + write
    python scripts/certify_l4_operations.py --dry-run       # report only
    python scripts/certify_l4_operations.py --check         # re-verify the file
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing  # noqa: E402
from nexus_ai_agent.nagar.l4_golden_certification import (  # noqa: E402
    CERTIFIED_OPERATIONS,
    L4GoldenWorkflowCertifier,
)
from nexus_ai_agent.nagar.l4_proof_engine import (  # noqa: E402
    REGISTRY_POLICY,
    L4OperationProofRecord,
    verify_l4_claim,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO_ROOT / "docs" / "audits" / "OPERATION_PROOF_REGISTRY.json"
SCHEMA = "nagar.operation_proof_registry.v1"

#: The kinds this harness observes. ``production_like`` is deliberately absent.
RECORDED_KINDS: tuple[str, ...] = ("runtime_execution", "artifact_evidence")

#: The method string every entry carries (the registry policy requires one).
METHOD = "scripts/certify_l4_operations.py (L4GoldenWorkflowCertifier.certify_all)"

#: Domain-separated, non-secret key material: a certification must be
#: re-verifiable on any machine, so it cannot depend on deployment secrets.
KEY_ID = "nagar-l4-certification"
_KEY_MATERIAL = hashlib.sha256(b"NAGAR\x00l4-certification\x00v1").digest()


def certification_keyring() -> StaticKeyRing:
    """The deterministic keyring a certification seals with (never a real secret)."""
    return StaticKeyRing({KEY_ID: _KEY_MATERIAL}, active_key_id=KEY_ID)


def source_revision() -> str:
    """The commit the evidence was observed at (never a guess)."""
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    revision = result.stdout.strip()
    return revision if result.returncode == 0 and revision else "UNKNOWN"


def _registry_document(proofs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "policy": REGISTRY_POLICY,
        "recorded_by": [
            "python -m nexus_ai_agent.nagar --check (verification only; does not append)",
            "CI execution harnesses that run a real operation and verify its artifact",
        ],
        "proofs": list(proofs),
    }


def certify(
    *,
    operations: Sequence[str] = CERTIFIED_OPERATIONS,
    workspace: Path | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run the certification and return ``(registry entries, failures)``."""
    owned = workspace is None
    root = Path(tempfile.mkdtemp(prefix="nagar-l4-certification-")) if owned else workspace
    assert root is not None
    keyring = certification_keyring()
    revision = source_revision()
    certifier = L4GoldenWorkflowCertifier(
        workspace=root,
        key_ring=keyring,
        source_revision=revision,
        connection_factory=_connect,
        integrity_errors=(_integrity_error(),),
        environment_fingerprint="golden-certification-v1",
    )
    certificates = certifier.certify_all(operations=operations)

    entries: list[dict[str, Any]] = []
    failures: list[str] = []
    for certificate in certificates:
        if not certificate.certified or certificate.proof is None:
            failures.append(
                f"{certificate.operation_id}: {certificate.epistemic_state}"
                f" ({', '.join(certificate.failure_reasons) or 'no reason recorded'})"
            )
            continue
        verification = verify_l4_claim(certificate.proof, keyring)
        if not verification.ok:
            failures.append(
                f"{certificate.operation_id}: proof did not verify {verification.failures}"
            )
            continue
        for kind in RECORDED_KINDS:
            entries.append(certificate.proof.to_registry_entry(kind=kind, method=METHOD))
    return entries, failures


def _connect(path: str) -> Any:
    import sqlite3

    return sqlite3.connect(path)


def _integrity_error() -> type[BaseException]:
    import sqlite3

    return sqlite3.IntegrityError


def verify_registry(path: Path = REGISTRY_PATH) -> list[str]:
    """Re-verify every committed entry; return the failures (empty means clean)."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    keyring = certification_keyring()
    problems: list[str] = []
    for index, entry in enumerate(payload.get("proofs", [])):
        label = f"proofs[{index}] {entry.get('operation_id', '?')} {entry.get('kind', '?')}"
        if entry.get("kind") not in RECORDED_KINDS:
            problems.append(f"{label}: unexpected kind")
            continue
        if not entry.get("method"):
            problems.append(f"{label}: no method recorded")
            continue
        proof = L4OperationProofRecord.from_registry_entry(entry)
        result = verify_l4_claim(proof, keyring)
        if not result.ok:
            problems.append(f"{label}: {', '.join(result.failures)}")
        if proof.proof_digest() != entry.get("proof_digest"):
            problems.append(f"{label}: proof_digest does not match the rebuilt record")
    return problems


def _merge(existing: dict[str, Any], fresh: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Append-only merge: an operation's entries are replaced, never another's."""
    replaced = {entry["operation_id"] for entry in fresh}
    kept = [
        entry for entry in existing.get("proofs", []) if entry.get("operation_id") not in replaced
    ]
    merged = kept + list(fresh)
    merged.sort(key=lambda entry: (entry["operation_id"], RECORDED_KINDS.index(entry["kind"])))
    return merged


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="report without writing")
    parser.add_argument("--check", action="store_true", help="re-verify the committed registry")
    parser.add_argument("--workspace", type=Path, default=None, help="keep artifacts here")
    parser.add_argument(
        "--operation", action="append", default=None, help="limit to these operations"
    )
    args = parser.parse_args(argv)

    if args.check:
        problems = verify_registry()
        for problem in problems:
            print(f"REGISTRY: {problem}")
        print(f"REGISTRY CHECK: {'GREEN' if not problems else 'RED'}")
        return 0 if not problems else 1

    operations = tuple(args.operation) if args.operation else CERTIFIED_OPERATIONS
    entries, failures = certify(operations=operations, workspace=args.workspace)
    for failure in failures:
        print(f"NOT CERTIFIED: {failure}")
    if failures:
        print("REFUSING TO RECORD: a partially certified run is not evidence")
        return 1

    existing = (
        json.loads(REGISTRY_PATH.read_text(encoding="utf-8")) if REGISTRY_PATH.is_file() else {}
    )
    document = _registry_document(_merge(existing, entries))
    operations_recorded = sorted({entry["operation_id"] for entry in document["proofs"]})
    print(
        f"CERTIFIED: {len(operations_recorded)} operations, {len(document['proofs'])} entries"
        f" (kinds: {', '.join(RECORDED_KINDS)})"
    )
    if args.dry_run:
        print("DRY RUN: nothing written")
        return 0
    REGISTRY_PATH.write_text(
        json.dumps(document, indent=2, ensure_ascii=False, sort_keys=False) + "\n", encoding="utf-8"
    )
    print(f"WROTE: {REGISTRY_PATH.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
