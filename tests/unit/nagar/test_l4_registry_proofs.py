"""The committed proof registry is verifiable evidence, not a stored claim.

``docs/audits/OPERATION_PROOF_REGISTRY.json`` is consumed by the truth engine
and never re-derived there, so the registry's own integrity has to be proven
somewhere: every entry must rebuild into the sealed record it was exported from
and re-verify against the key ring it names.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from nexus_ai_agent.nagar.l4_golden_certification import CERTIFIED_OPERATIONS
from nexus_ai_agent.nagar.l4_proof_engine import (
    REGISTRY_KINDS,
    REGISTRY_POLICY,
    L4EvidenceError,
    L4OperationProofRecord,
    verify_l4_claim,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
REGISTRY_PATH = REPO_ROOT / "docs" / "audits" / "OPERATION_PROOF_REGISTRY.json"
HARNESS_PATH = REPO_ROOT / "scripts" / "certify_l4_operations.py"


def _harness() -> ModuleType:
    spec = importlib.util.spec_from_file_location("certify_l4_operations", HARNESS_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def harness() -> ModuleType:
    return _harness()


@pytest.fixture(scope="module")
def registry() -> dict:
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def key_ring(harness: ModuleType):
    return harness.certification_keyring()


def test_the_registry_document_keeps_the_engine_policy(registry: dict) -> None:
    assert registry["schema"] == "nagar.operation_proof_registry.v1"
    assert registry["policy"] == REGISTRY_POLICY
    assert registry["recorded_by"]


def test_every_certified_operation_carries_the_observed_kinds(
    registry: dict, harness: ModuleType
) -> None:
    recorded = {(entry["operation_id"], entry["kind"]) for entry in registry["proofs"]}
    expected = {
        (operation_id, kind)
        for operation_id in CERTIFIED_OPERATIONS
        for kind in harness.RECORDED_KINDS
    }
    assert recorded == expected


def test_the_registry_never_claims_a_production_like_level(registry: dict) -> None:
    """L4 needs a production-like measurement; a CI certification run is not one."""
    kinds = {entry["kind"] for entry in registry["proofs"]}
    assert kinds == {"runtime_execution", "artifact_evidence"}
    assert "production_like" not in kinds


def test_every_entry_reverifies_from_its_own_bytes(registry: dict, key_ring) -> None:
    for entry in registry["proofs"]:
        assert entry["method"], entry["operation_id"]
        assert entry["source_revision"], entry["operation_id"]
        proof = L4OperationProofRecord.from_registry_entry(entry)
        result = verify_l4_claim(proof, key_ring)
        assert result.ok, (entry["operation_id"], result.failures)
        assert proof.proof_digest() == entry["proof_digest"]


def test_a_tampered_entry_is_refused(registry: dict, key_ring) -> None:
    """The signature binds the payload: flipping one byte must break verification."""
    entry = json.loads(json.dumps(registry["proofs"][0]))
    entry["artifact_evidence"]["size_bytes"] = int(entry["artifact_evidence"]["size_bytes"]) + 1

    proof = L4OperationProofRecord.from_registry_entry(entry)
    assert verify_l4_claim(proof, key_ring).ok is False


def test_the_harness_round_trips_a_sealed_entry(registry: dict) -> None:
    entry = registry["proofs"][0]
    proof = L4OperationProofRecord.from_registry_entry(entry)
    for kind in ("runtime_execution", "artifact_evidence"):
        rebuilt = proof.to_registry_entry(kind=kind, method=entry["method"])
        assert rebuilt["kind"] == kind
        assert rebuilt["method"] == entry["method"]
        assert rebuilt["proof_digest"] == entry["proof_digest"]


def test_an_unknown_kind_is_refused(registry: dict) -> None:
    proof = L4OperationProofRecord.from_registry_entry(registry["proofs"][0])
    with pytest.raises(L4EvidenceError, match="unknown proof kind"):
        proof.to_registry_entry(kind="vibes")
    assert set(REGISTRY_KINDS) == {"runtime_execution", "artifact_evidence", "production_like"}
