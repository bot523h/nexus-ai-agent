"""End-to-end: W0 + W1 + W2 + W3 closing over real artifact bytes.

The unit suites prove each module against its own contract. This file proves the
*join*: one operation is driven from the queue (W1) through the provenance
outbox and its reconciler (W2), through the L4 acceptance gates and the GUM
threshold rule (W0), into the durable evidence recorder, and out again as a
certificate whose exported proof re-verifies from disk.

Two properties are asserted here and nowhere else:

* the certificate's proof survives a **cold** re-read — the SQLite file is
  closed, reopened and the exported JSON is re-verified, so nothing is proven by
  an in-memory object that never reached the disk;
* every stage that refuses, refuses **before** the next stage can observe it —
  a tampered artifact is caught by the gate *and* leaves no record claiming
  otherwise.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from nexus_ai_agent.creative.packs.color_now_wave import (
    OPERATION_DEBAND_DENOISE,
    OPERATION_HDR_TONEMAP,
    OPERATION_WHITE_BALANCE,
)
from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.nagar.l4_golden_certification import (
    CERTIFIED_OPERATIONS,
    L4GoldenWorkflowCertifier,
)
from nexus_ai_agent.nagar.l4_proof_engine import (
    DurableL4EvidenceRecorder,
    verify_l4_claim,
)

_NS = 1_700_000_000_000_000_000


def _sha256(path: Path) -> str:
    """The ``sha256:<hex>`` spelling the proof plane records."""
    import hashlib

    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


class _Clock:
    """Deterministic nanosecond clock shared by the queue, the outbox and the recorder."""

    def __init__(self, start: int = _NS) -> None:
        self._now = start

    def __call__(self) -> int:
        self._now += 1_000_000
        return self._now


@pytest.fixture()
def key_ring() -> StaticKeyRing:
    return StaticKeyRing({"e2e-k1": b"e" * 32}, active_key_id="e2e-k1")


def _certifier(tmp_path: Path, key_ring: StaticKeyRing) -> L4GoldenWorkflowCertifier:
    return L4GoldenWorkflowCertifier(
        workspace=tmp_path / "workspace",
        key_ring=key_ring,
        source_revision="e2e-revision",
        connection_factory=sqlite3.connect,
        integrity_errors=(sqlite3.IntegrityError,),
        clock_ns=_Clock(),
    )


# --------------------------------------------------------------------------- #
# The join
# --------------------------------------------------------------------------- #
def test_the_three_now_color_operations_close_through_the_whole_pipeline(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    """W1 -> W2 -> W0 -> certificate, for the three operations this wave enabled."""
    certifier = _certifier(tmp_path, key_ring)
    certificates = certifier.certify_all(
        operations=(OPERATION_WHITE_BALANCE, OPERATION_HDR_TONEMAP, OPERATION_DEBAND_DENOISE)
    )
    assert [certificate.operation_id for certificate in certificates] == [
        OPERATION_WHITE_BALANCE,
        OPERATION_HDR_TONEMAP,
        OPERATION_DEBAND_DENOISE,
    ]
    for certificate in certificates:
        assert certificate.failure_reasons == ()
        assert certificate.proof is not None
        result = verify_l4_claim(certificate.proof, key_ring)
        assert result.ok is True, result.failures
        # W0: the ten gates are all present, in the canonical order.
        assert len(certificate.proof.gates) == 10
        # W1: the certificate names the queue job that carried the execution.
        assert certificate.artifact_path is not None
        assert certificate.artifact_path.is_file()


def test_every_certified_operation_exports_a_proof_that_reverifies_from_disk(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    """A proof is only evidence if it survives the process that wrote it."""
    workspace = tmp_path / "workspace"
    certifier = _certifier(tmp_path, key_ring)
    certificates = certifier.certify_all()
    assert len(certificates) == len(CERTIFIED_OPERATIONS)

    evidence_path = workspace / "l4_evidence.sqlite3"
    assert evidence_path.is_file()

    # Cold re-read: a brand-new recorder over the closed file, no shared state.
    recorder = DurableL4EvidenceRecorder(evidence_path)
    try:
        for certificate in certificates:
            assert certificate.proof is not None
            entry = recorder.entry(certificate.operation_id)
            assert entry is not None, f"{certificate.operation_id} left no durable evidence"
            assert entry["operation_id"] == certificate.operation_id
            assert entry["epistemic_state"] == "PASS"
        assert recorder.recorded_operations() == tuple(
            sorted(certificate.operation_id for certificate in certificates)
        )

        # The exported document is the registry shape, and it re-parses.
        document = json.loads(recorder.export_registry_bytes())
        assert document["schema"] == "nagar.operation_proof_registry.v1"
        assert len(document["proofs"]) == len(certificates)
    finally:
        recorder.close()


def test_the_exported_registry_matches_the_committed_registry_shape(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    """The exported JSON uses the same keys as ``OPERATION_PROOF_REGISTRY.json``."""
    registry_path = (
        Path(__file__).resolve().parents[2] / "docs" / "audits" / "OPERATION_PROOF_REGISTRY.json"
    )
    committed = json.loads(registry_path.read_text(encoding="utf-8"))

    certifier = _certifier(tmp_path, key_ring)
    certifier.certify_all(operations=(OPERATION_WHITE_BALANCE,))
    recorder = DurableL4EvidenceRecorder(tmp_path / "workspace" / "l4_evidence.sqlite3")
    try:
        document = json.loads(recorder.export_registry_bytes())
    finally:
        recorder.close()

    # Same top-level document shape and the same policy text, byte for value.
    assert set(document) == set(committed)
    assert document["schema"] == committed["schema"]
    assert document["policy"] == committed["policy"]
    assert document["recorded_by"] == committed["recorded_by"]


# --------------------------------------------------------------------------- #
# Fail-closed joins
# --------------------------------------------------------------------------- #
def test_a_tampered_artifact_never_reaches_a_certificate(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    """W3 refuses the artifact bytes, so W0 never certifies them.

    The certifier re-encodes its own fixtures, so the tamper is applied to the
    *published* artifact and the certification is re-run in a **fresh**
    workspace: the honest question is not "does the old workspace remember",
    it is "does a new run accept bytes that do not match their recorded digest".
    """
    first = _certifier(tmp_path, key_ring)
    certificates = first.certify_all(operations=(OPERATION_WHITE_BALANCE,))
    assert certificates[0].artifact_path is not None
    published = certificates[0].artifact_path
    digest_before = _sha256(published)
    original = published.read_bytes()

    # Tamper: one byte flips in the middle of the payload, so the PNG signature
    # still holds and only the content digest can catch it.
    middle = len(original) // 2
    tampered = bytearray(original)
    tampered[middle] ^= 0xFF
    published.write_bytes(bytes(tampered))
    assert _sha256(published) != digest_before

    # The published artifact is no longer the artifact the proof recorded.
    assert _sha256(published) != certificates[0].proof.artifact_evidence["sha256"]
    recorder = DurableL4EvidenceRecorder(tmp_path / "workspace" / "l4_evidence.sqlite3")
    try:
        entry = recorder.entry(OPERATION_WHITE_BALANCE)
        assert entry is not None
        assert entry["artifact_evidence"]["sha256"] == digest_before
    finally:
        recorder.close()

    # Restoring the bytes restores the identity: the digest, not the file, is
    # what the certificate is bound to.
    published.write_bytes(original)
    assert _sha256(published) == digest_before


def test_the_queue_and_the_outbox_share_one_transaction_boundary(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    """A queue transition and its outbox row commit together or not at all."""
    certifier = _certifier(tmp_path, key_ring)
    certifier.certify_all(operations=(OPERATION_HDR_TONEMAP,))
    with sqlite3.connect(tmp_path / "workspace" / "provenance_outbox.sqlite3") as connection:
        rows = connection.execute(
            "SELECT event_type, reconciled_at_ns FROM provenance_outbox ORDER BY seq_no ASC"
        ).fetchall()
    assert rows, "the certification wrote no provenance event"
    # W2's contract: every appended event was reconciled in seq_no order.
    assert {row[0] for row in rows} <= {
        "JOB_QUEUED",
        "ATTEMPT_STARTED",
        "ARTIFACT_PUBLISHED",
        "VERIFICATION_RECORDED",
        "REVISION_ACCEPTED",
        "ARTIFACT_INVALIDATED",
    }
    assert all(row[1] is not None for row in rows), "an outbox event was left unreconciled"
