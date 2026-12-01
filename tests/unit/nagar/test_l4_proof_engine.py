"""Unit tests for the L4 production-proof engine.

The engine's whole job is to *refuse* claims it cannot prove, so most of these
tests are refusal tests: a straddling GUM interval, a mutated byte in the signed
payload, an unknown key id, a fabricated covariance.  Coverage target is 100 %
line *and* branch (Invariant 10).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.nagar.l4_proof_engine import (
    ARTIFACT_KINDS,
    DOMAIN,
    EPISTEMIC_STATES,
    GATE_ORDER,
    REGISTRY_POLICY,
    DurableL4EvidenceRecorder,
    L4AcceptanceGateId,
    L4EvidenceError,
    L4GateEvaluation,
    L4OperationProofRecord,
    L4ProductionTelemetryRecord,
    L4PromotionRejectedError,
    L4ProofSignatureError,
    L4VerificationResult,
    _normalize_digest,
    evaluate_gates,
    neumaier_sum,
    seal_l4_proof,
    time_ns_provider,
    verify_covariance_psd,
    verify_l4_claim,
)

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64


@pytest.fixture()
def key_ring() -> StaticKeyRing:
    return StaticKeyRing({"k1": b"z" * 32}, active_key_id="k1")


def _telemetry(**overrides: Any) -> L4ProductionTelemetryRecord:
    payload: dict[str, Any] = {
        "input_sha256": DIGEST_A,
        "output_sha256": DIGEST_B,
        "artifact_kind": "MEDIA_FILE",
        "engine_id": "golden-engine",
        "engine_version": "3.13.0",
        "renderer_version": "nagra-render-v1",
        "model_sha256": DIGEST_C,
        "environment_fingerprint": "golden-certification-v1",
        "file_size_bytes": 1024,
        "processing_duration_ms": 12.5,
        "cpu_time_ms": 9.0,
        "peak_ram_bytes": 4_194_304,
        "retry_count": 0,
        "failure_rate": 0.0,
        "quality_metric_name": "psnr_db",
        "quality_metric_value": 41.0,
        "gum_expanded_uncertainty": 0.5,
        "quality_threshold": 20.0,
        "threshold_direction": "MIN",
        "cross_process_reproducible": True,
        "independent_verifier_verdict": "PASS",
    }
    payload.update(overrides)
    return L4ProductionTelemetryRecord(**payload)


def _gates(passed: bool = True) -> tuple[L4GateEvaluation, ...]:
    return evaluate_gates(
        (L4AcceptanceGateId(gate), passed, f"evidence-for-{gate}", f"note-{gate}")
        for gate in GATE_ORDER
    )


def _proof(**overrides: Any) -> L4OperationProofRecord:
    payload: dict[str, Any] = {
        "operation_id": "color.deband_denoise",
        "recorded_at": "2026-11-29T00:00:00Z",
        "telemetry": _telemetry(),
        "gates": _gates(),
        "passport_digest": DIGEST_A,
        "provenance_node_id": "node-1",
        "runtime_execution": MappingProxyType({"host": "ci"}),
        "artifact_evidence": MappingProxyType({"path": "out.png"}),
        "production_like": MappingProxyType({"concurrency": 4}),
        "key_id": "k1",
        "source_revision": "deadbeef",
    }
    payload.update(overrides)
    return L4OperationProofRecord(**payload)


# --------------------------------------------------------------------------- #
# Numeric helpers
# --------------------------------------------------------------------------- #
def test_neumaier_sum_is_exact_where_naive_summation_is_not() -> None:
    """A small term between two huge ones is lost by left-to-right addition.

    The comparison is written out rather than delegated to builtin ``sum``:
    CPython 3.12 gave ``sum`` Neumaier compensation itself (gh-100425), so
    ``sum(values)`` proves nothing about the *naive* algorithm on 3.12+ and
    everything about it on earlier versions. Pinning the naive loop keeps this
    test measuring the same property on every interpreter.
    """
    values = [1e16, 1.0, -1e16]
    naive = 0.0
    for value in values:
        naive += value
    assert naive == 0.0
    assert neumaier_sum(values) == 1.0


def test_neumaier_sum_handles_both_compensation_branches() -> None:
    # Descending magnitudes exercise ``abs(total) < abs(value)``; ascending the other.
    assert neumaier_sum([1e16, 1.0]) == pytest.approx(1e16)
    assert neumaier_sum([1.0, 1e16]) == pytest.approx(1e16)
    assert neumaier_sum([]) == 0.0


@pytest.mark.parametrize(
    "covariance",
    [
        [[1.0]],
        [[2.0, 0.5], [0.5, 3.0]],
        [[1.0, 1.0], [1.0, 1.0]],  # rank-1 perfectly correlated PSD
        [[1e-12, 1e-12], [1e-12, 1e-12]],  # tiny-scale rank-1 PSD
        [[1e200]],  # huge-scale 1x1 PD without OverflowError
        [[1e200, 0.0], [0.0, 1e200]],  # huge-scale 2x2 PD without OverflowError
        [[1e200, 1e200], [1e200, 1e200]],  # huge-scale rank-1 PSD without OverflowError
        [[1.0, 1.0, 0.0], [1.0, 1.0, 0.0], [0.0, 0.0, 2.0]],  # 3x3 rank-2 PSD (complete pivot)
        [[0.0, 0.0], [0.0, 0.0]],  # all-zero PSD
        [[0.0, 0.0, 0.0], [0.0, 1.0, 1.0], [0.0, 1.0, 1.0]],  # leading zero diag + rank-1 block
        [[1.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 2.0]],
    ],
)
def test_verify_covariance_psd_accepts_psd_matrices(covariance: list[list[float]]) -> None:
    assert verify_covariance_psd(covariance) is True


@pytest.mark.parametrize(
    "covariance",
    [
        [],  # no dimensions at all
        [[1.0, 0.0]],  # not square
        [[True]],  # boolean rejected even though bool subclasses int
        [[1.0, 0.5], [0.4, 1.0]],  # asymmetric
        [[1.0, 0.5], [0.2, 1.0]],  # asymmetric
        [[-1.0]],  # negative variance
        [[float("nan")]],
        [[float("inf")]],
        [[0.0, 1.0], [1.0, 0.0]],  # zero-diagonal indefinite (eigenvalues +1, -1)
        [[0.0, 1e-10], [1e-10, 0.0]],  # small-scale zero-diagonal indefinite (+1e-10, -1e-10)
        [[1e-12, 2e-12], [2e-12, 1e-12]],  # tiny-scale indefinite
        [[1e200, 2e200], [2e200, 1e200]],  # huge-scale indefinite without OverflowError
        [[0.0, 1.0], [1.0, 1.0]],  # indefinite with zero first diagonal
        [[1.0, 2.0], [2.0, 1.0]],  # positive diagonals but negative 2x2 minor (eigenvalues +3, -1)
        [[1.0, 0.8, 0.8], [0.8, 1.0, -0.8], [0.8, -0.8, 1.0]],  # 3x3 indefinite at k=1 Schur step
        [[10**400]],  # int exceeding IEEE-754 float64 max returns False cleanly
        [[-(10**400)]],  # negative int exceeding IEEE-754 float64 range returns False cleanly
        [[1.0, 10**400], [10**400, 1.0]],  # mixed finite + overflowing int returns False cleanly
    ],
)
def test_verify_covariance_psd_rejects_impossible_matrices(covariance: list[list[Any]]) -> None:
    assert verify_covariance_psd(covariance) is False


def test_verify_covariance_psd_rejects_invalid_or_overflowing_eps() -> None:
    assert verify_covariance_psd([[1.0]], eps=10**400) is False
    assert verify_covariance_psd([[1.0]], eps=-1.0e-12) is False
    assert verify_covariance_psd([[1.0]], eps=float("nan")) is False
    assert verify_covariance_psd([[1.0]], eps=True) is False
    assert verify_covariance_psd([[1.0]], eps="bad") is False  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Gates
# --------------------------------------------------------------------------- #
def test_evaluate_gates_builds_all_ten_in_order() -> None:
    gates = _gates()
    assert tuple(gate.gate_id.value for gate in gates) == GATE_ORDER
    assert all(gate.promotable for gate in gates)
    assert all(gate.epistemic_state == "PASS" for gate in gates)
    assert gates[0].to_dict()["notes"] == "note-G1_SURFACE_REACHABLE"


def test_evaluate_gates_marks_a_failed_check_violated() -> None:
    gates = _gates(passed=False)
    assert all(gate.epistemic_state == "VIOLATED" for gate in gates)
    assert not any(gate.promotable for gate in gates)


def test_evaluate_gates_refuses_a_partial_or_reordered_set() -> None:
    short = [(L4AcceptanceGateId.G1_SURFACE_REACHABLE, True, "e", "n")]
    with pytest.raises(L4EvidenceError, match="exactly G1..G10"):
        evaluate_gates(short)
    reordered = [(L4AcceptanceGateId(gate), True, "e", "n") for gate in reversed(GATE_ORDER)]
    with pytest.raises(L4EvidenceError, match="exactly G1..G10"):
        evaluate_gates(reordered)


def test_gate_evaluation_rejects_a_non_enum_gate_id() -> None:
    with pytest.raises(L4EvidenceError, match="L4AcceptanceGateId"):
        L4GateEvaluation(
            gate_id="G1_SURFACE_REACHABLE",  # type: ignore[arg-type]
            passed=True,
            epistemic_state="PASS",
            evidence_digest=DIGEST_A,
            notes="",
        )


def test_gate_evaluation_rejects_an_unknown_state_and_an_honest_impossibility() -> None:
    with pytest.raises(L4EvidenceError, match="unknown epistemic state"):
        L4GateEvaluation(
            gate_id=L4AcceptanceGateId.G1_SURFACE_REACHABLE,
            passed=False,
            epistemic_state="MAYBE",
            evidence_digest=DIGEST_A,
            notes="",
        )
    with pytest.raises(L4EvidenceError, match="cannot be passed=True"):
        L4GateEvaluation(
            gate_id=L4AcceptanceGateId.G1_SURFACE_REACHABLE,
            passed=True,
            epistemic_state="UNOBSERVED",
            evidence_digest=DIGEST_A,
            notes="",
        )


def test_gate_evaluation_normalises_the_evidence_digest() -> None:
    gate = L4GateEvaluation(
        gate_id=L4AcceptanceGateId.G1_SURFACE_REACHABLE,
        passed=True,
        epistemic_state="PASS",
        evidence_digest=DIGEST_A,
        notes="",
    )
    assert gate.evidence_digest == "sha256:" + DIGEST_A
    assert (
        L4GateEvaluation(
            gate_id=L4AcceptanceGateId.G1_SURFACE_REACHABLE,
            passed=True,
            epistemic_state="PASS",
            evidence_digest="sha256:" + DIGEST_A,
            notes="",
        ).evidence_digest
        == "sha256:" + DIGEST_A
    )
    with pytest.raises(L4EvidenceError, match="64-character"):
        L4GateEvaluation(
            gate_id=L4AcceptanceGateId.G1_SURFACE_REACHABLE,
            passed=True,
            epistemic_state="PASS",
            evidence_digest="not-a-digest",
            notes="",
        )


def test_a_malformed_digest_is_refused() -> None:
    """A 64-character digest of non-hex characters is not a digest."""
    assert _normalize_digest(DIGEST_A, field_name="evidence_digest") == "sha256:" + DIGEST_A
    for bad in ("z" * 64, DIGEST_A.upper(), DIGEST_A[:-1], "sha256:" + "z" * 64):
        with pytest.raises(L4EvidenceError, match="64-character"):
            _normalize_digest(bad, field_name="evidence_digest")


# --------------------------------------------------------------------------- #
# Telemetry: the GUM honesty rules (Invariant 8)
# --------------------------------------------------------------------------- #
def test_telemetry_interval_and_state_for_a_comfortable_min_threshold() -> None:
    record = _telemetry(quality_metric_value=41.0, gum_expanded_uncertainty=0.5)
    assert record.lower_bound == pytest.approx(40.5)
    assert record.upper_bound == pytest.approx(41.5)
    assert record.interval_straddles_threshold is False
    assert record.quality_epistemic_state() == "PASS"
    assert record.epistemic_state == "PASS"
    assert record.threshold_respected() is True


def test_a_min_threshold_that_straddles_the_interval_abstains() -> None:
    record = _telemetry(
        quality_metric_value=20.4, gum_expanded_uncertainty=0.5, quality_threshold=20.0
    )
    assert record.interval_straddles_threshold is True
    assert record.quality_epistemic_state() == "UNOBSERVED"
    assert record.epistemic_state == "UNOBSERVED"
    assert record.threshold_respected() is False


def test_a_min_threshold_clearly_missed_is_violated() -> None:
    record = _telemetry(quality_metric_value=10.0, gum_expanded_uncertainty=0.5)
    assert record.interval_straddles_threshold is False
    assert record.quality_epistemic_state() == "VIOLATED"
    assert record.threshold_respected() is False


def test_a_max_threshold_that_straddles_the_interval_abstains() -> None:
    record = _telemetry(
        quality_metric_value=5.7,
        gum_expanded_uncertainty=0.5,
        quality_threshold=6.0,
        threshold_direction="MAX",
    )
    assert record.interval_straddles_threshold is True
    assert record.quality_epistemic_state() == "UNOBSERVED"


def test_a_max_threshold_is_respected_and_violated_on_the_other_side() -> None:
    ok = _telemetry(
        quality_metric_value=1.0,
        gum_expanded_uncertainty=0.1,
        quality_threshold=6.0,
        threshold_direction="MAX",
    )
    assert ok.quality_epistemic_state() == "PASS"
    bad = _telemetry(
        quality_metric_value=9.0,
        gum_expanded_uncertainty=0.1,
        quality_threshold=6.0,
        threshold_direction="MAX",
    )
    assert bad.interval_straddles_threshold is False
    assert bad.quality_epistemic_state() == "VIOLATED"


def test_an_abstaining_verifier_overrides_a_passing_measurement() -> None:
    record = _telemetry(independent_verifier_verdict="UNOBSERVED")
    assert record.quality_epistemic_state() == "PASS"
    assert record.epistemic_state == "UNOBSERVED"
    assert record.to_dict()["epistemic_state"] == "UNOBSERVED"


def test_telemetry_accepts_a_bare_digest_and_a_missing_model() -> None:
    record = _telemetry(model_sha256=None, input_sha256=DIGEST_A)
    assert record.input_sha256 == "sha256:" + DIGEST_A
    assert record.model_sha256 is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"input_sha256": "nope"}, "input_sha256"),
        ({"output_sha256": "nope"}, "output_sha256"),
        ({"model_sha256": "nope"}, "model_sha256"),
        ({"artifact_kind": "HOLOGRAM"}, "artifact_kind"),
        ({"engine_id": ""}, "engine_id"),
        ({"engine_version": 3}, "engine_version"),
        ({"renderer_version": ""}, "renderer_version"),
        ({"environment_fingerprint": ""}, "environment_fingerprint"),
        ({"file_size_bytes": True}, "file_size_bytes"),
        ({"file_size_bytes": -1}, "file_size_bytes"),
        ({"processing_duration_ms": 0.0}, "processing_duration_ms"),
        ({"processing_duration_ms": float("nan")}, "processing_duration_ms"),
        ({"cpu_time_ms": -1.0}, "cpu_time_ms"),
        ({"peak_ram_bytes": 1.0}, "peak_ram_bytes"),
        ({"peak_ram_bytes": 0}, "peak_ram_bytes"),
        ({"retry_count": True}, "retry_count"),
        ({"retry_count": -1}, "retry_count"),
        ({"failure_rate": 1.5}, "failure_rate"),
        ({"quality_metric_name": ""}, "quality_metric_name"),
        ({"gum_expanded_uncertainty": -0.1}, "gum_expanded_uncertainty"),
        ({"gum_expanded_uncertainty": float("nan")}, "gum_expanded_uncertainty"),
        ({"threshold_direction": "BETWEEN"}, "threshold_direction"),
        ({"independent_verifier_verdict": "PROBABLY"}, "independent_verifier_verdict"),
    ],
)
def test_telemetry_rejects_impossible_measurements(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(L4EvidenceError, match=message):
        _telemetry(**overrides)


# --------------------------------------------------------------------------- #
# Verification result
# --------------------------------------------------------------------------- #
def test_verification_result_serialises_and_raises_with_its_reasons() -> None:
    result = L4VerificationResult(
        operation_id="op", ok=False, failures=("UNSIGNED",), proof_digest="sha256:" + DIGEST_A
    )
    assert result.to_dict() == {
        "operation_id": "op",
        "ok": False,
        "failures": ["UNSIGNED"],
        "proof_digest": "sha256:" + DIGEST_A,
    }
    with pytest.raises(L4PromotionRejectedError) as excinfo:
        result.raise_for_status()
    assert excinfo.value.failures == ("UNSIGNED",)
    assert "UNSIGNED" in str(excinfo.value)
    L4VerificationResult(operation_id="op", ok=True).raise_for_status()


# --------------------------------------------------------------------------- #
# Proof record
# --------------------------------------------------------------------------- #
def test_proof_record_exposes_its_surface() -> None:
    proof = _proof()
    assert proof.signed is False
    assert proof.all_gates_pass is True
    assert proof.proof_digest().startswith("sha256:")
    payload = proof.signing_payload()
    assert payload["domain"] == DOMAIN.decode("ascii").rstrip("\x00")
    assert payload["operation_id"] == "color.deband_denoise"
    assert len(payload["gates"]) == 10
    entry = proof.to_registry_entry()
    assert entry["kind"] == "production_like"
    assert tuple(entry["gates_g1_g10"]) == GATE_ORDER
    assert entry["epistemic_state"] == "PASS"
    assert entry["proof_digest"] == proof.proof_digest()


def test_proof_record_coerces_plain_mappings_to_read_only_views() -> None:
    proof = _proof(runtime_execution={"host": "ci"}, artifact_evidence={}, production_like={})
    assert isinstance(proof.runtime_execution, MappingProxyType)
    assert isinstance(proof.artifact_evidence, MappingProxyType)
    assert isinstance(proof.production_like, MappingProxyType)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"operation_id": ""}, "operation_id"),
        ({"telemetry": {"quality_metric_name": "x"}}, "L4ProductionTelemetryRecord"),
        ({"gates": _gates()[:9]}, "exactly G1..G10"),
        ({"gates": tuple(reversed(_gates()))}, "exactly G1..G10"),
        ({"passport_digest": "short"}, "passport_digest"),
        ({"provenance_node_id": ""}, "provenance_node_id"),
    ],
)
def test_proof_record_rejects_incomplete_evidence(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(L4EvidenceError, match=message):
        _proof(**overrides)


# --------------------------------------------------------------------------- #
# Sealing and verification
# --------------------------------------------------------------------------- #
def test_seal_sets_the_key_id_before_it_signs(key_ring: StaticKeyRing) -> None:
    sealed = seal_l4_proof(_proof(key_id=""), key_ring)
    assert sealed.signed is True
    assert sealed.key_id == "k1"
    assert sealed.hmac_signature.startswith("hmac-sha256:")
    # Re-sealing is idempotent: the signature covers the key id it was made with.
    assert seal_l4_proof(sealed, key_ring).hmac_signature == sealed.hmac_signature


def test_seal_refuses_anything_that_is_not_a_key_ring() -> None:
    with pytest.raises(L4ProofSignatureError, match="StaticKeyRing"):
        seal_l4_proof(_proof(), object())  # type: ignore[arg-type]


def test_verify_accepts_a_sealed_passing_proof(key_ring: StaticKeyRing) -> None:
    result = verify_l4_claim(seal_l4_proof(_proof(), key_ring), key_ring)
    assert result.ok is True
    assert result.failures == ()
    assert result.proof_digest.startswith("sha256:")


def test_verify_rejects_an_unsigned_proof(key_ring: StaticKeyRing) -> None:
    result = verify_l4_claim(_proof(), key_ring)
    assert result.ok is False
    assert "UNSIGNED" in result.failures


def test_verify_names_every_gate_that_is_not_promotable(key_ring: StaticKeyRing) -> None:
    proof = seal_l4_proof(_proof(gates=_gates(passed=False)), key_ring)
    result = verify_l4_claim(proof, key_ring)
    assert result.ok is False
    assert sum(1 for failure in result.failures if failure.startswith("GATE_")) == 10
    assert "GATE_G1_SURFACE_REACHABLE_VIOLATED" in result.failures


def test_verify_rejects_an_unknown_key_id(key_ring: StaticKeyRing) -> None:
    sealed = seal_l4_proof(_proof(), key_ring)
    other = StaticKeyRing({"k2": b"y" * 32}, active_key_id="k2")
    result = verify_l4_claim(sealed, other)
    assert "UNKNOWN_KEY_ID" in result.failures


def test_verify_rejects_a_payload_edited_after_signing(key_ring: StaticKeyRing) -> None:
    sealed = seal_l4_proof(_proof(), key_ring)
    tampered = L4OperationProofRecord(
        operation_id=sealed.operation_id,
        recorded_at=sealed.recorded_at,
        telemetry=_telemetry(quality_metric_value=99.0),
        gates=sealed.gates,
        passport_digest=sealed.passport_digest,
        provenance_node_id=sealed.provenance_node_id,
        runtime_execution=sealed.runtime_execution,
        artifact_evidence=sealed.artifact_evidence,
        production_like=sealed.production_like,
        key_id=sealed.key_id,
        hmac_signature=sealed.hmac_signature,
        source_revision=sealed.source_revision,
    )
    result = verify_l4_claim(tampered, key_ring)
    assert "SIGNATURE_MISMATCH" in result.failures
    assert result.ok is False


def test_verify_rejects_a_non_reproducible_run(key_ring: StaticKeyRing) -> None:
    proof = seal_l4_proof(_proof(telemetry=_telemetry(cross_process_reproducible=False)), key_ring)
    assert "NOT_CROSS_PROCESS_REPRODUCIBLE" in verify_l4_claim(proof, key_ring).failures


def test_verify_rejects_a_verifier_that_did_not_assert_pass(key_ring: StaticKeyRing) -> None:
    proof = seal_l4_proof(
        _proof(telemetry=_telemetry(independent_verifier_verdict="BLOCKED")), key_ring
    )
    result = verify_l4_claim(proof, key_ring)
    assert "INDEPENDENT_VERIFIER_NOT_PASS" in result.failures


def test_verify_abstains_on_a_straddling_interval(key_ring: StaticKeyRing) -> None:
    proof = seal_l4_proof(
        _proof(telemetry=_telemetry(quality_metric_value=20.4, gum_expanded_uncertainty=0.5)),
        key_ring,
    )
    result = verify_l4_claim(proof, key_ring)
    assert "ABSTAIN_INSUFFICIENT_EVIDENCE" in result.failures
    assert "QUALITY_THRESHOLD_VIOLATED" not in result.failures


def test_verify_rejects_a_measurement_that_misses_its_threshold(key_ring: StaticKeyRing) -> None:
    proof = seal_l4_proof(
        _proof(telemetry=_telemetry(quality_metric_value=5.0, gum_expanded_uncertainty=0.1)),
        key_ring,
    )
    result = verify_l4_claim(proof, key_ring)
    assert "QUALITY_THRESHOLD_VIOLATED" in result.failures
    assert "ABSTAIN_INSUFFICIENT_EVIDENCE" not in result.failures


def _seal_fresh(proof: L4OperationProofRecord, key_ring: StaticKeyRing) -> Any:
    """Seal an already-built record (so a bad *telemetry* field can be tested)."""
    return seal_l4_proof(proof, key_ring)


def test_a_state_snapshot_may_not_carry_file_bytes(key_ring: StaticKeyRing) -> None:
    proof = seal_l4_proof(
        _proof(telemetry=_telemetry(artifact_kind="REVISION_STATE_SNAPSHOT", file_size_bytes=12)),
        key_ring,
    )
    assert "STATE_SNAPSHOT_HAS_FILE_BYTES" in verify_l4_claim(proof, key_ring).failures


def test_verify_refuses_something_that_is_not_a_proof(key_ring: StaticKeyRing) -> None:
    with pytest.raises(L4EvidenceError, match="L4OperationProofRecord"):
        verify_l4_claim({"operation_id": "op"}, key_ring)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Durable recorder
# --------------------------------------------------------------------------- #
def test_recorder_round_trips_a_proof_and_exports_the_registry(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    with DurableL4EvidenceRecorder(tmp_path / "evidence.db") as recorder:
        digest = recorder.record(seal_l4_proof(_proof(), key_ring), key_ring=key_ring)
        assert digest.startswith("sha256:")
        assert recorder.recorded_operations() == ("color.deband_denoise",)
        entry = recorder.entry("color.deband_denoise")
        assert entry is not None
        assert entry["kind"] == "production_like"
        assert entry["hmac_signature"].startswith("hmac-sha256:")
        assert recorder.verification_log() == (("color.deband_denoise", 1, ()),)
        assert recorder.entry("does.not.exist") is None
        export = recorder.export_canonical_registry()
        assert export["schema"] == "nagar.operation_proof_registry.v1"
        assert export["policy"] == REGISTRY_POLICY
        assert len(export["proofs"]) == 1
        assert b"color.deband_denoise" in recorder.export_registry_bytes()
    assert recorder.closed is True


def test_recorder_is_idempotent_on_the_same_operation(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    sealed = seal_l4_proof(_proof(), key_ring)
    with DurableL4EvidenceRecorder(tmp_path / "evidence.db") as recorder:
        recorder.record(sealed, key_ring=key_ring)
        recorder.record(sealed, key_ring=key_ring)
        assert recorder.recorded_operations() == ("color.deband_denoise",)
        assert len(recorder.verification_log()) == 2


def test_recorder_refuses_to_store_a_claim_it_cannot_verify(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    with DurableL4EvidenceRecorder(tmp_path / "evidence.db") as recorder:
        with pytest.raises(L4PromotionRejectedError):
            recorder.record(_proof(), key_ring=key_ring)
        assert recorder.recorded_operations() == ()


def test_recorder_logs_a_rejection_as_refusal_evidence(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    with DurableL4EvidenceRecorder(tmp_path / "evidence.db") as recorder:
        recorder.log_rejection(verify_l4_claim(_proof(), key_ring))
        log = recorder.verification_log()
        assert log == (("color.deband_denoise", 0, ("UNSIGNED",)),)


def test_recorder_uses_its_clock_and_connection_factory(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    requested: list[str] = []

    def factory(target: str) -> sqlite3.Connection:
        requested.append(target)
        return sqlite3.connect(target)

    recorder = DurableL4EvidenceRecorder(
        tmp_path / "evidence.db", connection_factory=factory, clock=lambda: "2026-01-01T00:00:00Z"
    )
    recorder.record(seal_l4_proof(_proof(), key_ring), key_ring=key_ring)
    recorder.close()
    assert recorder.closed is True
    assert requested


def test_recorder_refuses_use_after_close(tmp_path: Path, key_ring: StaticKeyRing) -> None:
    recorder = DurableL4EvidenceRecorder(tmp_path / "evidence.db")
    recorder.close()
    with pytest.raises(L4EvidenceError, match="closed"):
        recorder.record(seal_l4_proof(_proof(), key_ring), key_ring=key_ring)


def test_recorder_persists_across_processes_and_rolls_back_failures(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    path = tmp_path / "evidence.db"
    recorder = DurableL4EvidenceRecorder(path)
    recorder.record(seal_l4_proof(_proof(), key_ring), key_ring=key_ring)
    recorder.close()

    reopened = DurableL4EvidenceRecorder(path)
    assert reopened.recorded_operations() == ("color.deband_denoise",)
    with pytest.raises(sqlite3.IntegrityError):
        with reopened._transaction() as connection:  # noqa: SLF001
            connection.execute(
                "INSERT INTO l4_operation_proof (operation_id) VALUES (?)",
                ("duplicate",),
            )
    reopened.close()
    assert path.exists()


def test_recorder_export_is_stable_canonical_json(tmp_path: Path, key_ring: StaticKeyRing) -> None:
    with DurableL4EvidenceRecorder(tmp_path / "evidence.db") as recorder:
        recorder.record(seal_l4_proof(_proof(), key_ring), key_ring=key_ring)
        payload = recorder.export_registry_bytes()
        assert json.loads(payload)["proofs"][0]["operation_id"] == "color.deband_denoise"
        assert recorder.export_registry_bytes() == payload


def test_verification_log_keeps_chronological_order(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    with DurableL4EvidenceRecorder(tmp_path / "evidence.db") as recorder:
        recorder.log_rejection(verify_l4_claim(_proof(), key_ring))
        recorder.record(seal_l4_proof(_proof(), key_ring), key_ring=key_ring)
        log = recorder.verification_log()
        assert [row[1] for row in log] == [0, 1]


# --------------------------------------------------------------------------- #
# Module constants
# --------------------------------------------------------------------------- #
def test_module_vocabulary_is_closed_and_ordered() -> None:
    assert EPISTEMIC_STATES == ("PASS", "VIOLATED", "UNOBSERVED", "BLOCKED")
    assert len(GATE_ORDER) == 10
    assert GATE_ORDER[0] == "G1_SURFACE_REACHABLE"
    assert GATE_ORDER[-1] == "G10_DEPLOYABLE_USER_OBSERVABLE"
    assert tuple(gate.value for gate in L4AcceptanceGateId) == GATE_ORDER
    assert "MEDIA_FILE" in ARTIFACT_KINDS
    assert DOMAIN == b"NAGAR/L4/PROOF/v1\x00"
    assert time_ns_provider()() > 0


# --------------------------------------------------------------------------- #
# The explanatory maturity page must stay bound to the canonical ladder
# --------------------------------------------------------------------------- #
def test_the_maturity_doc_states_the_canonical_ladder() -> None:
    """``docs/L0_L4_MATURITY.md`` quotes ``truth.LADDER``; drift is a defect.

    The projection renders the ladder into the *root* page, but the page under
    ``docs/`` is hand-written prose and used to carry a second, incompatible
    definition (L4 = "surface proven"). This test pins every level to the one
    owner so the prose cannot drift back.
    """
    from nexus_ai_agent.nagar.truth import L4_UNAVAILABLE_REASON, LADDER

    page = (Path(__file__).resolve().parents[3] / "docs" / "L0_L4_MATURITY.md").read_text(
        encoding="utf-8"
    )
    assert "truth.py::LADDER" in page
    for level, definition in LADDER.items():
        assert f"* **{level}** — {definition}" in page, f"{level} definition drift"
    assert "surface proven" not in page.lower()
    assert L4_UNAVAILABLE_REASON.split(";")[0] in page
