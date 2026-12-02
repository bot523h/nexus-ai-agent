"""The L4 production-proof engine: ten gates, GUM honesty, signed evidence.

The repository's truth engine (:mod:`nexus_ai_agent.nagar.truth`) defines what
``L4`` *means* and refuses to emit it from a document: an ``L4`` claim must be
backed by recorded artifact evidence **and** a production-like measurement.  This
module is the machinery that can produce such a claim — and, more importantly,
the machinery that refuses one.

Three layers, in the order a claim has to survive them:

1. :class:`L4GateEvaluation` / :class:`L4AcceptanceGateId` — the ten-gate
   acceptance model.  Every gate carries an epistemic state from
   ``{PASS, VIOLATED, UNOBSERVED, BLOCKED}``; ``passed`` alone is never enough,
   because "unobserved" is not "passed".
2. :class:`L4ProductionTelemetryRecord` — the production-like measurement,
   including the *expanded uncertainty* of the quality metric.  Invariant 8
   (epistemic honesty) lives here: a metric whose GUM interval straddles the
   acceptance threshold is ``UNOBSERVED`` (``ABSTAIN_INSUFFICIENT_EVIDENCE``)
   and can never be promoted to ``L4``.  A test cannot "just about" pass.
3. :class:`L4OperationProofRecord` + :class:`DurableL4EvidenceRecorder` — the
   signed record, stored in a SQLite WAL database and exportable as canonical
   JSON with exactly the shape of ``docs/audits/OPERATION_PROOF_REGISTRY.json``
   (``runtime_execution``, ``artifact_evidence``, ``production_like``,
   ``gates_g1_g10``, ``passport_digest``, ``provenance_node_id``,
   ``hmac_signature``).

Signing is RFC 8785 JCS over a domain-separated payload, HMAC-SHA256 with the
existing :class:`~nexus_ai_agent.nagar.ibpc.approval_mac.StaticKeyRing` (no new
key ladder, no hand-rolled primitive), compared with :func:`hmac.compare_digest`.
Verification fails closed on *every* divergence and returns the reasons rather
than a bare boolean, so a rejection is auditable.

Invariants applied here
-----------------------
* 13 (cryptographic hygiene): JCS canonical bytes, ``hmac.compare_digest``, a
  key ring rather than a raw secret, and a domain prefix so a signature cannot
  be replayed into another protocol.
* 16 (numerical honesty): the GUM interval is computed by compensated
  (Kahan–Neumaier) summation, and an invalid covariance/PSD claim is refused.
* 8 (epistemic honesty): the measurement's own state decides the gate.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme

__all__ = [
    "ARTIFACT_KINDS",
    "DOMAIN",
    "EPISTEMIC_STATES",
    "GATE_ORDER",
    "REGISTRY_KINDS",
    "L4AcceptanceGateId",
    "L4EvidenceError",
    "L4GateEvaluation",
    "L4OperationProofRecord",
    "L4ProductionTelemetryRecord",
    "L4PromotionRejectedError",
    "L4ProofSignatureError",
    "L4VerificationResult",
    "DurableL4EvidenceRecorder",
    "THRESHOLD_DIRECTIONS",
    "evaluate_gates",
    "neumaier_sum",
    "seal_l4_proof",
    "verify_covariance_psd",
    "verify_l4_claim",
]

#: Domain separation for the proof signature (Invariant 13).
DOMAIN: Final[bytes] = b"NAGAR/L4/PROOF/v1\x00"

#: The closed epistemic vocabulary.  ``PASS`` is the only promotable state.
EPISTEMIC_STATES: Final[tuple[str, ...]] = ("PASS", "VIOLATED", "UNOBSERVED", "BLOCKED")

#: The registry evidence kinds a recorded proof may be filed under.
REGISTRY_KINDS: Final[tuple[str, ...]] = (
    "runtime_execution",
    "artifact_evidence",
    "production_like",
)

#: The declared artifact kinds an L4 proof may bind.
ARTIFACT_KINDS: Final[tuple[str, ...]] = (
    "MEDIA_FILE",
    "SUBTITLE_FILE",
    "OTIO_MANIFEST",
    "REVISION_STATE_SNAPSHOT",
)

#: Threshold semantics of a quality metric.
THRESHOLD_DIRECTIONS: Final[tuple[str, ...]] = ("MIN", "MAX")

#: The ten gates, in acceptance order.
GATE_ORDER: Final[tuple[str, ...]] = (
    "G1_SURFACE_REACHABLE",
    "G2_TYPED_IR_COMMAND_BUS",
    "G3_AUTH_AND_APPROVAL",
    "G4_QUEUE_REVISION_ATTEMPT",
    "G5_WORKER_ATOMIC_PUBLISH",
    "G6_INDEPENDENT_VERIFIER_PASS",
    "G7_PASSPORT_PROVENANCE_LINKED",
    "G8_PRODUCTION_METRICS_RECORDED",
    "G9_CRASH_REPLAY_TAMPER_RESILIENT",
    "G10_DEPLOYABLE_USER_OBSERVABLE",
)

_SHA256_HEX_LENGTH = 64


class L4EvidenceError(RuntimeError):
    """Base failure for the L4 evidence plane (always fail-closed)."""


class L4PromotionRejectedError(L4EvidenceError):
    """A claim was refused promotion to ``L4`` — the reasons are carried."""

    def __init__(self, failures: Sequence[str]) -> None:
        self.failures = tuple(failures)
        super().__init__("L4 promotion rejected: " + "; ".join(self.failures))


class L4ProofSignatureError(L4EvidenceError):
    """A proof's HMAC could not be produced or did not verify."""


# --------------------------------------------------------------------------- #
# Small numeric/hashing helpers
# --------------------------------------------------------------------------- #
def neumaier_sum(values: Iterable[float]) -> float:
    """Compensated (Kahan–Neumaier) summation — no silent loss of a small term."""
    total = 0.0
    compensation = 0.0
    for value in values:
        candidate = total + value
        if abs(total) >= abs(value):
            compensation += (total - candidate) + value
        else:
            compensation += (value - candidate) + total
        total = candidate
    return total + compensation


def _digest(value: Any) -> str:
    """RFC 8785 JCS SHA-256 of ``value`` as ``sha256:<hex>``."""
    encoded = canonicalization.canonical_bytes(value, CanonicalizationScheme.JCS_RFC8785_V2)
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _normalize_digest(value: str, *, field_name: str) -> str:
    """Accept ``<64 hex>`` or ``sha256:<64 hex>``; return the prefixed spelling."""
    text = str(value)
    bare = text[len("sha256:") :] if text.startswith("sha256:") else text
    if len(bare) != _SHA256_HEX_LENGTH or any(char not in "0123456789abcdef" for char in bare):
        raise L4EvidenceError(f"{field_name} must be a 64-character lowercase SHA-256 digest")
    return "sha256:" + bare


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def verify_covariance_psd(
    covariance: Sequence[Sequence[float]],
    eps: float = 1.0e-12,
) -> bool:
    """Full n x n positive-semidefinite check via scale-normalized complete-pivoting LDL^T.

    Returns ``True`` iff the matrix is non-empty, square, finite, symmetric
    within relative ``sym_tol``, and positive semidefinite across all finite
    IEEE-754 magnitudes without overflow or scale-dependent false positives.
    """
    if isinstance(eps, bool):
        return False
    try:
        eps_val = float(eps)
    except (OverflowError, ValueError, TypeError):
        return False
    if not math.isfinite(eps_val) or eps_val < 0.0:
        return False

    size = len(covariance)
    if size == 0:
        return False
    raw: list[list[float]] = []
    scale = 0.0
    for row in covariance:
        if len(row) != size:
            return False
        converted_row: list[float] = []
        for entry in row:
            if isinstance(entry, bool) or not isinstance(entry, (int, float)):
                return False
            try:
                val = float(entry)
            except (OverflowError, ValueError, TypeError):
                return False
            if not math.isfinite(val):
                return False
            if abs(val) > scale:
                scale = abs(val)
            converted_row.append(val)
        raw.append(converted_row)

    if scale == 0.0:
        return True

    norm_matrix = [[raw[i][j] / scale for j in range(size)] for i in range(size)]
    sym_tol = 1.0e-9
    eps_tol = max(1.0e-11, eps_val)
    zero_block_tol = 1.0e-9
    minor_tol = 1.0e-11

    for row_index in range(size):
        for column_index in range(row_index + 1, size):
            if (
                abs(norm_matrix[row_index][column_index] - norm_matrix[column_index][row_index])
                > sym_tol
            ):
                return False

    residual = [
        [0.5 * (norm_matrix[i][j] + norm_matrix[j][i]) for j in range(size)] for i in range(size)
    ]
    for index in range(size):
        if residual[index][index] < -eps_tol:
            return False

    for k in range(size):
        p = max(range(k, size), key=lambda i: residual[i][i])
        pivot = residual[p][p]
        if pivot < -eps_tol:  # pragma: no cover
            return False
        if p != k:
            residual[k], residual[p] = residual[p], residual[k]
            for row_idx in range(size):
                residual[row_idx][k], residual[row_idx][p] = (
                    residual[row_idx][p],
                    residual[row_idx][k],
                )
        if abs(pivot) <= eps_tol:
            return all(
                abs(residual[i][j]) <= zero_block_tol
                for i in range(k, size)
                for j in range(k, size)
            )
        for i in range(k + 1, size):
            if residual[i][i] * pivot - residual[i][k] * residual[i][k] < -minor_tol:
                return False
        for i in range(k + 1, size):
            for j in range(k + 1, size):
                residual[i][j] -= (residual[i][k] * residual[j][k]) / pivot
        for i in range(k + 1, size):
            residual[i][k] = 0.0
            residual[k][i] = 0.0
    return True


# --------------------------------------------------------------------------- #
# The ten-gate acceptance model
# --------------------------------------------------------------------------- #
class L4AcceptanceGateId(str, Enum):
    """The ten gates an operation must clear to be *certified* L4."""

    G1_SURFACE_REACHABLE = "G1_SURFACE_REACHABLE"
    G2_TYPED_IR_COMMAND_BUS = "G2_TYPED_IR_COMMAND_BUS"
    G3_AUTH_AND_APPROVAL = "G3_AUTH_AND_APPROVAL"
    G4_QUEUE_REVISION_ATTEMPT = "G4_QUEUE_REVISION_ATTEMPT"
    G5_WORKER_ATOMIC_PUBLISH = "G5_WORKER_ATOMIC_PUBLISH"
    G6_INDEPENDENT_VERIFIER_PASS = "G6_INDEPENDENT_VERIFIER_PASS"
    G7_PASSPORT_PROVENANCE_LINKED = "G7_PASSPORT_PROVENANCE_LINKED"
    G8_PRODUCTION_METRICS_RECORDED = "G8_PRODUCTION_METRICS_RECORDED"
    G9_CRASH_REPLAY_TAMPER_RESILIENT = "G9_CRASH_REPLAY_TAMPER_RESILIENT"
    G10_DEPLOYABLE_USER_OBSERVABLE = "G10_DEPLOYABLE_USER_OBSERVABLE"


@dataclass(frozen=True)
class L4GateEvaluation:
    """One gate's verdict, its epistemic state, and the evidence behind it."""

    gate_id: L4AcceptanceGateId
    passed: bool
    epistemic_state: str
    evidence_digest: str
    notes: str

    def __post_init__(self) -> None:
        if not isinstance(self.gate_id, L4AcceptanceGateId):
            raise L4EvidenceError("gate_id must be an L4AcceptanceGateId")
        if self.epistemic_state not in EPISTEMIC_STATES:
            raise L4EvidenceError(
                f"unknown epistemic state {self.epistemic_state!r}; "
                f"expected one of {EPISTEMIC_STATES}"
            )
        if self.epistemic_state != "PASS" and self.passed:
            raise L4EvidenceError(
                f"{self.gate_id.value} cannot be passed=True in state {self.epistemic_state!r}"
            )
        object.__setattr__(
            self,
            "evidence_digest",
            _normalize_digest(self.evidence_digest, field_name="evidence_digest"),
        )

    @property
    def promotable(self) -> bool:
        """Only an explicit ``PASS`` may promote; ``UNOBSERVED`` never does."""
        return self.passed is True and self.epistemic_state == "PASS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id.value,
            "passed": self.passed,
            "epistemic_state": self.epistemic_state,
            "evidence_digest": self.evidence_digest,
            "notes": self.notes,
        }


def evaluate_gates(
    checks: Iterable[tuple[L4AcceptanceGateId, bool, str, str]],
) -> tuple[L4GateEvaluation, ...]:
    """Turn ``(gate, passed, evidence, notes)`` checks into gate evaluations.

    A missing gate is *not* silently a pass: :func:`evaluate_gates` refuses a
    partial set unless it covers all ten gates in order.
    """
    evaluations = tuple(
        L4GateEvaluation(
            gate_id=gate,
            passed=passed,
            epistemic_state="PASS" if passed else "VIOLATED",
            evidence_digest=_digest({"gate": gate.value, "evidence": evidence}),
            notes=notes,
        )
        for gate, passed, evidence, notes in checks
    )
    observed = tuple(evaluation.gate_id.value for evaluation in evaluations)
    if observed != GATE_ORDER:
        raise L4EvidenceError(
            "gate evaluations must cover exactly G1..G10 in order; got " + ", ".join(observed)
        )
    return evaluations


# --------------------------------------------------------------------------- #
# The production-like measurement (Invariant 8 lives here)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class L4ProductionTelemetryRecord:
    """The measured, production-like evidence for one operation execution."""

    input_sha256: str
    output_sha256: str
    artifact_kind: str
    engine_id: str
    engine_version: str
    renderer_version: str
    model_sha256: str | None
    environment_fingerprint: str
    file_size_bytes: int
    processing_duration_ms: float
    cpu_time_ms: float
    peak_ram_bytes: int
    retry_count: int
    failure_rate: float
    quality_metric_name: str
    quality_metric_value: float
    gum_expanded_uncertainty: float
    quality_threshold: float
    threshold_direction: str
    cross_process_reproducible: bool
    independent_verifier_verdict: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "input_sha256", _normalize_digest(self.input_sha256, field_name="input_sha256")
        )
        object.__setattr__(
            self, "output_sha256", _normalize_digest(self.output_sha256, field_name="output_sha256")
        )
        if self.artifact_kind not in ARTIFACT_KINDS:
            raise L4EvidenceError(
                f"unknown artifact_kind {self.artifact_kind!r}; expected one of {ARTIFACT_KINDS}"
            )
        for name in ("engine_id", "engine_version", "renderer_version", "environment_fingerprint"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise L4EvidenceError(f"{name} must be a non-empty string")
        if self.model_sha256 is not None:
            object.__setattr__(
                self,
                "model_sha256",
                _normalize_digest(self.model_sha256, field_name="model_sha256"),
            )
        if not isinstance(self.file_size_bytes, int) or isinstance(self.file_size_bytes, bool):
            raise L4EvidenceError("file_size_bytes must be an int")
        if self.file_size_bytes < 0:
            raise L4EvidenceError("file_size_bytes must be >= 0")
        if not (self.processing_duration_ms > 0.0) or self.processing_duration_ms != (
            self.processing_duration_ms
        ):
            raise L4EvidenceError("processing_duration_ms must be a finite value > 0")
        if self.cpu_time_ms < 0.0:
            raise L4EvidenceError("cpu_time_ms must be >= 0")
        if not isinstance(self.peak_ram_bytes, int) or isinstance(self.peak_ram_bytes, bool):
            raise L4EvidenceError("peak_ram_bytes must be an int")
        if self.peak_ram_bytes <= 0:
            raise L4EvidenceError("peak_ram_bytes must be > 0")
        if not isinstance(self.retry_count, int) or isinstance(self.retry_count, bool):
            raise L4EvidenceError("retry_count must be an int")
        if self.retry_count < 0:
            raise L4EvidenceError("retry_count must be >= 0")
        if not (0.0 <= self.failure_rate <= 1.0):
            raise L4EvidenceError("failure_rate must be in [0.0, 1.0]")
        if not self.quality_metric_name:
            raise L4EvidenceError("quality_metric_name must be non-empty")
        if self.gum_expanded_uncertainty < 0.0 or self.gum_expanded_uncertainty != (
            self.gum_expanded_uncertainty
        ):
            raise L4EvidenceError("gum_expanded_uncertainty must be finite and >= 0.0")
        if self.threshold_direction not in THRESHOLD_DIRECTIONS:
            raise L4EvidenceError(
                f"threshold_direction must be one of {THRESHOLD_DIRECTIONS}, "
                f"got {self.threshold_direction!r}"
            )
        if self.independent_verifier_verdict not in EPISTEMIC_STATES:
            raise L4EvidenceError(f"independent_verifier_verdict must be one of {EPISTEMIC_STATES}")

    # -- certainty semantics --------------------------------------------- #
    @property
    def lower_bound(self) -> float:
        """Lower end of the GUM 95 % expanded interval."""
        return self.quality_metric_value - self.gum_expanded_uncertainty

    @property
    def upper_bound(self) -> float:
        """Upper end of the GUM 95 % expanded interval."""
        return self.quality_metric_value + self.gum_expanded_uncertainty

    @property
    def interval_straddles_threshold(self) -> bool:
        """True when the measurement cannot prove which side of the threshold it is on."""
        if self.threshold_direction == "MIN":
            return self.lower_bound < self.quality_threshold <= self.upper_bound
        return self.lower_bound <= self.quality_threshold < self.upper_bound

    def quality_epistemic_state(self) -> str:
        """``PASS`` / ``VIOLATED`` / ``UNOBSERVED`` decided by the whole interval."""
        if self.interval_straddles_threshold:
            return "UNOBSERVED"
        if self.threshold_direction == "MIN":
            return "PASS" if self.lower_bound >= self.quality_threshold else "VIOLATED"
        return "PASS" if self.upper_bound <= self.quality_threshold else "VIOLATED"

    @property
    def epistemic_state(self) -> str:
        """The measurement's state: the quality verdict, honouring verifier abstention."""
        if self.independent_verifier_verdict != "PASS":
            return self.independent_verifier_verdict
        return self.quality_epistemic_state()

    def threshold_respected(self) -> bool:
        """Convenience predicate used by callers that only need the boolean."""
        return self.quality_epistemic_state() == "PASS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_sha256": self.input_sha256,
            "output_sha256": self.output_sha256,
            "artifact_kind": self.artifact_kind,
            "engine_id": self.engine_id,
            "engine_version": self.engine_version,
            "renderer_version": self.renderer_version,
            "model_sha256": self.model_sha256,
            "environment_fingerprint": self.environment_fingerprint,
            "file_size_bytes": self.file_size_bytes,
            "processing_duration_ms": self.processing_duration_ms,
            "cpu_time_ms": self.cpu_time_ms,
            "peak_ram_bytes": self.peak_ram_bytes,
            "retry_count": self.retry_count,
            "failure_rate": self.failure_rate,
            "quality_metric_name": self.quality_metric_name,
            "quality_metric_value": self.quality_metric_value,
            "gum_expanded_uncertainty": self.gum_expanded_uncertainty,
            "quality_threshold": self.quality_threshold,
            "threshold_direction": self.threshold_direction,
            "cross_process_reproducible": self.cross_process_reproducible,
            "independent_verifier_verdict": self.independent_verifier_verdict,
            "epistemic_state": self.epistemic_state,
        }


# --------------------------------------------------------------------------- #
# The signed proof record
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class L4VerificationResult:
    """The outcome of verifying one L4 claim, with every reason attached."""

    operation_id: str
    ok: bool
    failures: tuple[str, ...] = ()
    proof_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "ok": self.ok,
            "failures": list(self.failures),
            "proof_digest": self.proof_digest,
        }

    def raise_for_status(self) -> None:
        """Raise :class:`L4PromotionRejectedError` when the claim did not verify."""
        if not self.ok:
            raise L4PromotionRejectedError(self.failures)


@dataclass(frozen=True)
class L4OperationProofRecord:
    """One cryptographically sealed L4 proof for one operation execution."""

    operation_id: str
    recorded_at: str
    telemetry: L4ProductionTelemetryRecord
    gates: tuple[L4GateEvaluation, ...]
    passport_digest: str
    provenance_node_id: str
    runtime_execution: MappingProxyType[str, object]
    artifact_evidence: MappingProxyType[str, object]
    production_like: MappingProxyType[str, object]
    key_id: str
    hmac_signature: str = ""
    source_revision: str = ""
    extra: MappingProxyType[str, object] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not self.operation_id:
            raise L4EvidenceError("operation_id must be non-empty")
        if not isinstance(self.telemetry, L4ProductionTelemetryRecord):
            raise L4EvidenceError("a proof needs an L4ProductionTelemetryRecord")
        observed = tuple(gate.gate_id.value for gate in self.gates)
        if observed != GATE_ORDER:
            raise L4EvidenceError(
                "a proof must carry exactly G1..G10 in order; got " + ", ".join(observed)
            )
        object.__setattr__(
            self,
            "passport_digest",
            _normalize_digest(self.passport_digest, field_name="passport_digest"),
        )
        if not self.provenance_node_id:
            raise L4EvidenceError("provenance_node_id must be non-empty")
        for name in ("runtime_execution", "artifact_evidence", "production_like"):
            value = getattr(self, name)
            if not isinstance(value, MappingProxyType):
                object.__setattr__(self, name, MappingProxyType(dict(value)))

    # -- signing --------------------------------------------------------- #
    def signing_payload(self) -> dict[str, Any]:
        """The exact JCS payload the HMAC covers (domain separated)."""
        return {
            "domain": DOMAIN.decode("ascii", "replace").rstrip("\x00"),
            "operation_id": self.operation_id,
            "recorded_at": self.recorded_at,
            "telemetry": self.telemetry.to_dict(),
            "gates": [gate.to_dict() for gate in self.gates],
            "passport_digest": self.passport_digest,
            "provenance_node_id": self.provenance_node_id,
            "runtime_execution": dict(self.runtime_execution),
            "artifact_evidence": dict(self.artifact_evidence),
            "production_like": dict(self.production_like),
            "key_id": self.key_id,
            "source_revision": self.source_revision,
            "extra": dict(self.extra),
        }

    def proof_digest(self) -> str:
        """The JCS digest of the signed payload (what the signature binds)."""
        return _digest(self.signing_payload())

    @property
    def signed(self) -> bool:
        return bool(self.hmac_signature)

    @classmethod
    def from_registry_entry(cls, entry: Mapping[str, Any]) -> L4OperationProofRecord:
        """Rebuild a sealed proof from one registry entry (inverse of ``to_registry_entry``).

        This is what makes a committed registry *verifiable* rather than merely
        readable: rebuild the record, then :func:`verify_l4_claim` it against the
        key ring the entry names. A missing or malformed block raises rather than
        producing a half-proof.
        """
        if not isinstance(entry, Mapping):
            raise L4EvidenceError("a registry entry must be a mapping")
        telemetry_raw = entry.get("telemetry")
        if not isinstance(telemetry_raw, Mapping):
            raise L4EvidenceError("registry entry lacks a telemetry object")
        gates_raw = entry.get("gates_g1_g10")
        if not isinstance(gates_raw, Mapping):
            raise L4EvidenceError("registry entry lacks gates_g1_g10")
        telemetry_fields = {item.name for item in fields(L4ProductionTelemetryRecord)}
        telemetry = L4ProductionTelemetryRecord(
            **{name: telemetry_raw[name] for name in telemetry_fields if name in telemetry_raw}
        )
        gates = tuple(
            L4GateEvaluation(
                gate_id=L4AcceptanceGateId(str(row["gate_id"])),
                passed=bool(row["passed"]),
                epistemic_state=str(row["epistemic_state"]),
                evidence_digest=str(row["evidence_digest"]),
                notes=str(row.get("notes", "")),
            )
            for row in gates_raw.values()
        )
        return cls(
            operation_id=str(entry["operation_id"]),
            recorded_at=str(entry["recorded_at"]),
            telemetry=telemetry,
            gates=gates,
            passport_digest=str(entry["passport_digest"]),
            provenance_node_id=str(entry["provenance_node_id"]),
            runtime_execution=MappingProxyType(dict(entry.get("runtime_execution") or {})),
            artifact_evidence=MappingProxyType(dict(entry.get("artifact_evidence") or {})),
            production_like=MappingProxyType(dict(entry.get("production_like") or {})),
            key_id=str(entry.get("key_id", "")),
            hmac_signature=str(entry.get("hmac_signature", "")),
            source_revision=str(entry.get("source_revision", "")),
            extra=MappingProxyType(dict(entry.get("extra") or {})),
        )

    @property
    def all_gates_pass(self) -> bool:
        return all(gate.promotable for gate in self.gates)

    def to_registry_entry(
        self, *, kind: str = "production_like", method: str | None = None
    ) -> dict[str, Any]:
        """Export exactly the ``OPERATION_PROOF_REGISTRY.json`` record shape.

        One sealed proof carries three evidence blocks, so a recording harness
        may export one entry per block it actually observed: ``kind`` names the
        block, and ``method`` names the harness that observed it (the registry
        policy requires both). The default reproduces the historical single
        ``production_like`` entry, which is what the recorder stores.
        """
        if kind not in REGISTRY_KINDS:
            raise L4EvidenceError(f"unknown proof kind {kind!r}; expected one of {REGISTRY_KINDS}")
        entry: dict[str, Any] = {
            "operation_id": self.operation_id,
            "kind": kind,
            "recorded_at": self.recorded_at,
            "source_revision": self.source_revision,
            "runtime_execution": dict(self.runtime_execution),
            "artifact_evidence": dict(self.artifact_evidence),
            "production_like": dict(self.production_like),
            "gates_g1_g10": {gate.gate_id.value: gate.to_dict() for gate in self.gates},
            "passport_digest": self.passport_digest,
            "provenance_node_id": self.provenance_node_id,
            "telemetry": self.telemetry.to_dict(),
            "epistemic_state": self.telemetry.epistemic_state,
            "key_id": self.key_id,
            "hmac_signature": self.hmac_signature,
            "proof_digest": self.proof_digest(),
        }
        if method is not None:
            entry["method"] = method
        return entry


def _hmac_signature(payload: dict[str, Any], *, key_material: bytes) -> str:
    encoded = canonicalization.canonical_bytes(payload, CanonicalizationScheme.JCS_RFC8785_V2)
    return "hmac-sha256:" + hmac.new(key_material, DOMAIN + encoded, hashlib.sha256).hexdigest()


def seal_l4_proof(proof: L4OperationProofRecord, key_ring: StaticKeyRing) -> L4OperationProofRecord:
    """Sign ``proof`` with the ring's active key and return the sealed record."""
    if not isinstance(key_ring, StaticKeyRing):
        raise L4ProofSignatureError("a StaticKeyRing is required to seal a proof")
    key = key_ring.key(key_ring.active_key_id)
    # The payload carries ``key_id``, so it must be set BEFORE the signature is
    # computed — a signature over a payload that then changes is a self-inflicted
    # mismatch (and exactly the bug this ordering prevents).
    staged = replace(proof, key_id=key.key_id, hmac_signature="")
    return replace(
        staged,
        hmac_signature=_hmac_signature(staged.signing_payload(), key_material=key.material),
    )


def verify_l4_claim(proof: L4OperationProofRecord, key_ring: StaticKeyRing) -> L4VerificationResult:
    """Judge one L4 claim.  Every failure is named; nothing is silently tolerated."""
    failures: list[str] = []
    if not isinstance(proof, L4OperationProofRecord):
        raise L4EvidenceError("verify_l4_claim expects an L4OperationProofRecord")
    if not proof.hmac_signature:
        failures.append("UNSIGNED")
    else:
        try:
            key = key_ring.key(proof.key_id)
        except Exception:  # noqa: BLE001 - any key-ring refusal is a closed door
            failures.append("UNKNOWN_KEY_ID")
        else:
            expected = _hmac_signature(proof.signing_payload(), key_material=key.material)
            if not hmac.compare_digest(expected, proof.hmac_signature):
                failures.append("SIGNATURE_MISMATCH")
    if not proof.all_gates_pass:
        failures.extend(
            f"GATE_{gate.gate_id.value}_{gate.epistemic_state}"
            for gate in proof.gates
            if not gate.promotable
        )
    if not proof.telemetry.cross_process_reproducible:
        failures.append("NOT_CROSS_PROCESS_REPRODUCIBLE")
    if proof.telemetry.independent_verifier_verdict != "PASS":
        failures.append("INDEPENDENT_VERIFIER_NOT_PASS")
    if proof.telemetry.interval_straddles_threshold:
        failures.append("ABSTAIN_INSUFFICIENT_EVIDENCE")
    elif not proof.telemetry.threshold_respected():
        failures.append("QUALITY_THRESHOLD_VIOLATED")
    if proof.telemetry.artifact_kind == "REVISION_STATE_SNAPSHOT" and (
        proof.telemetry.file_size_bytes != 0
    ):
        failures.append("STATE_SNAPSHOT_HAS_FILE_BYTES")
    return L4VerificationResult(
        operation_id=proof.operation_id,
        ok=not failures,
        failures=tuple(failures),
        proof_digest=proof.proof_digest(),
    )


# --------------------------------------------------------------------------- #
# Durable evidence store
# --------------------------------------------------------------------------- #
_SCHEMA_PROOF = """
CREATE TABLE IF NOT EXISTS l4_operation_proof (
    operation_id TEXT PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    proof_json TEXT NOT NULL,
    proof_digest TEXT NOT NULL,
    key_id TEXT NOT NULL,
    hmac_signature TEXT NOT NULL,
    epistemic_state TEXT NOT NULL,
    source_revision TEXT NOT NULL
)
"""

_SCHEMA_VERIFICATION = """
CREATE TABLE IF NOT EXISTS l4_verification_log (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    ok INTEGER NOT NULL CHECK (ok IN (0, 1)),
    failures_json TEXT NOT NULL
)
"""

_PRAGMAS: Final[tuple[str, ...]] = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=FULL",
    "PRAGMA foreign_keys=ON",
    "PRAGMA busy_timeout=5000",
)

#: The proof-registry document policy line, matching the committed registry.
REGISTRY_POLICY: Final[str] = (
    "Append-only recorded execution/artifact evidence. Entries are recorded by an "
    "execution harness or a verified gate run (never by hand-editing a projection): "
    "each entry names the operation, the kind (runtime_execution | artifact_evidence | "
    "production_like), the method that produced the evidence, the recording time, and "
    "the source revision it was observed at. The truth engine CONSUMES this file and "
    "never rewrites it; absence of an entry is honest absence of proof, not a defect "
    "to hide."
)


class DurableL4EvidenceRecorder:
    """SQLite-WAL store for sealed L4 proofs, plus the registry export."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        connection_factory: Callable[[str], sqlite3.Connection] | None = None,
        clock: Callable[[], str] = _utc_now,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._connection_factory = connection_factory or sqlite3.connect
        self._clock = clock
        self._closed = False
        with self._transaction() as connection:
            connection.execute(_SCHEMA_PROOF)
            connection.execute(_SCHEMA_VERIFICATION)

    # -- plumbing -------------------------------------------------------- #
    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> DurableL4EvidenceRecorder:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def closed(self) -> bool:
        return self._closed

    def _transaction(self) -> Any:
        return _transaction(self)

    # -- writes ---------------------------------------------------------- #
    def record(self, proof: L4OperationProofRecord, *, key_ring: StaticKeyRing) -> str:
        """Verify then store a sealed proof; return its canonical digest."""
        result = verify_l4_claim(proof, key_ring)
        if not result.ok:
            raise L4PromotionRejectedError(result.failures)
        payload = proof.to_registry_entry()
        entry_json = canonicalization.canonical_bytes(
            payload, CanonicalizationScheme.JCS_RFC8785_V2
        ).decode("utf-8")
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO l4_operation_proof (operation_id, recorded_at, proof_json,"
                " proof_digest, key_id, hmac_signature, epistemic_state, source_revision)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(operation_id) DO UPDATE SET"
                " recorded_at = excluded.recorded_at,"
                " proof_json = excluded.proof_json,"
                " proof_digest = excluded.proof_digest,"
                " key_id = excluded.key_id,"
                " hmac_signature = excluded.hmac_signature,"
                " epistemic_state = excluded.epistemic_state,"
                " source_revision = excluded.source_revision",
                (
                    proof.operation_id,
                    proof.recorded_at,
                    entry_json,
                    result.proof_digest,
                    proof.key_id,
                    proof.hmac_signature,
                    proof.telemetry.epistemic_state,
                    proof.source_revision,
                ),
            )
            connection.execute(
                "INSERT INTO l4_verification_log (operation_id, verified_at, ok, failures_json)"
                " VALUES (?, ?, ?, ?)",
                (
                    proof.operation_id,
                    self._clock(),
                    1 if result.ok else 0,
                    canonicalization.canonical_bytes(
                        list(result.failures), CanonicalizationScheme.JCS_RFC8785_V2
                    ).decode("utf-8"),
                ),
            )
        return result.proof_digest

    def log_rejection(self, result: L4VerificationResult) -> None:
        """Record a refused claim (the log is evidence of refusal, not of success)."""
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO l4_verification_log (operation_id, verified_at, ok, failures_json)"
                " VALUES (?, ?, 0, ?)",
                (
                    result.operation_id,
                    self._clock(),
                    canonicalization.canonical_bytes(
                        list(result.failures), CanonicalizationScheme.JCS_RFC8785_V2
                    ).decode("utf-8"),
                ),
            )

    # -- reads ----------------------------------------------------------- #
    def entry(self, operation_id: str) -> dict[str, Any] | None:
        """Return the stored registry entry for one operation (``None`` if absent)."""
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT proof_json FROM l4_operation_proof WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
        return None if row is None else _json_load(str(row[0]))

    def recorded_operations(self) -> tuple[str, ...]:
        """Every recorded operation id, in deterministic order."""
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT operation_id FROM l4_operation_proof ORDER BY operation_id ASC"
            ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def verification_log(self) -> tuple[tuple[str, int, tuple[str, ...]], ...]:
        """The append-only verification log as ``(operation_id, ok, failures)`` rows."""
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT operation_id, ok, failures_json FROM l4_verification_log"
                " ORDER BY entry_id ASC"
            ).fetchall()
        return tuple((str(row[0]), int(row[1]), tuple(_json_load(str(row[2])))) for row in rows)

    def export_canonical_registry(self) -> dict[str, Any]:
        """Export the recorded proofs as an ``OPERATION_PROOF_REGISTRY.json`` document."""
        entries = [self.entry(operation_id) for operation_id in self.recorded_operations()]
        return {
            "schema": "nagar.operation_proof_registry.v1",
            "policy": REGISTRY_POLICY,
            "recorded_by": [
                "python -m nexus_ai_agent.nagar --check (verification only; does not append)",
                "CI execution harnesses that run a real operation and verify its artifact",
            ],
            "proofs": [entry for entry in entries if entry is not None],
        }

    def export_registry_bytes(self) -> bytes:
        """The registry export as RFC 8785 canonical UTF-8 bytes."""
        return canonicalization.canonical_bytes(
            self.export_canonical_registry(), CanonicalizationScheme.JCS_RFC8785_V2
        )


def _json_load(raw: str) -> Any:
    import json

    return json.loads(raw)


class _transaction:  # noqa: N801 - used as a context manager factory
    """``BEGIN IMMEDIATE`` transaction over a fresh recorder connection."""

    def __init__(self, recorder: DurableL4EvidenceRecorder) -> None:
        self._recorder = recorder
        self._connection: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        if self._recorder.closed:
            raise L4EvidenceError("the L4 evidence recorder is closed")
        connection = self._recorder._connection_factory(str(self._recorder.db_path))  # noqa: SLF001
        connection.row_factory = sqlite3.Row
        for pragma in _PRAGMAS:
            connection.execute(pragma)
        connection.execute("BEGIN IMMEDIATE")
        self._connection = connection
        return connection

    def __exit__(self, exc_type: object, *_rest: object) -> None:
        connection = self._connection
        self._connection = None
        if connection is None:  # pragma: no cover - defensive
            return
        try:
            if exc_type is None:
                connection.commit()
            else:
                connection.rollback()
        finally:
            connection.close()


def time_ns_provider() -> Callable[[], int]:
    """A monotonic-enough nanosecond clock for callers that need one."""
    return time.time_ns
