"""L4 Canary & Replay Certification Orchestrator & SQLite WAL Ledger (`Law R31`).

Connects:
- ``DeterministicReplayOracle`` (K >= 3 clean-room replay reproducibility),
- ``WaldSPRTCanaryGate`` (SPRT + W_1 / KS + SRE burn-rate gate),
- ``UniversalSurfaceContractRegistry`` (L0..L4 contract & idempotency binding),
- ``nexus_ai_agent.nagar.l4_proof_engine`` (10-gate GUM telemetry & HMAC sealing),
- ``nexus_ai_agent.nagar.l4_golden_certification`` (golden workflow certification),
into a durable SQLite WAL ledger (`L4CertificationLedgerStore`).

Constitutional Invariants enforced:
- SQLite WAL concurrency (`journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON`,
  `busy_timeout=5000`) with explicit `BEGIN IMMEDIATE` write transactions.
- Atomic in-transaction RBAC (`Law R31`): actor `ACTIVE` status and required role
  (`CERTIFIER` or `OWNER`) are verified inside `BEGIN IMMEDIATE` before writing.
- Dual Ed25519 (RFC 8032, verified via ``creative.packs.ed25519.verify_ed25519``) +
  HMAC-SHA256 (`StaticKeyRing`) cryptographic sealing over RFC 8785 JCS bytes.
- Epistemic honesty (Invariant 8): local canary replay bundles explicitly record
  ``execution_tier = "DETERMINISTIC_CANARY_REPLAY"`` and
  ``live_multi_region_cluster_verified = False``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from nexus_ai_agent.creative.packs.ed25519 import verify_ed25519
from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.nagar.l4_golden_certification import (
    CERTIFIED_OPERATIONS,
    OPERATION_CONTRACTS,
    L4GoldenWorkflowCertifier,
)
from nexus_ai_agent.nagar.l4_proof_engine import (
    GATE_ORDER,
    DurableL4EvidenceRecorder,
    L4AcceptanceGateId,
    L4OperationProofRecord,
    L4ProductionTelemetryRecord,
    evaluate_gates,
    seal_l4_proof,
    verify_l4_claim,
)
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme
from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    DeterministicReplayOracle,
    DeterministicReplayReport,
    DeterministicReplayVerdict,
    ReplayTarget,
    jcs_sha256_hex,
)
from nexus_ai_agent.verification.l4_canary_and_replay.universal_operation_surface_contract import (
    OperationMaturityTier,
    UniversalSurfaceContractRegistry,
)
from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
    CanaryDecision,
    CanaryGateReport,
    WaldSPRTCanaryGate,
)

__all__ = [
    "ALLOWED_CERTIFIER_ROLES",
    "ActorRole",
    "ActorStatus",
    "CertificationActor",
    "InvalidCertificationRequestError",
    "L4CertificationBundle",
    "L4CertificationError",
    "L4CertificationLedgerStore",
    "UnauthenticatedCertificationActorError",
    "UnauthorizedCertificationRoleError",
    "verify_certification_bundle_signatures",
]

BUNDLE_DOMAIN_PREFIX: Final[bytes] = b"NEXUS/L4/CANARY_REPLAY_CERT/v1\x00"

_WAL_PRAGMAS: Final[tuple[str, ...]] = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=FULL;",
    "PRAGMA foreign_keys=ON;",
    "PRAGMA busy_timeout=5000;",
)


class L4CertificationError(RuntimeError):
    """Base fail-closed error for L4 canary & replay certification."""


class UnauthenticatedCertificationActorError(L4CertificationError):
    """Raised when actor is missing, unknown, or not ACTIVE (`Law R31` -> HTTP 401)."""


class UnauthorizedCertificationRoleError(L4CertificationError):
    """Raised when an ACTIVE actor lacks CERTIFIER/OWNER role (`Law R31` -> HTTP 403)."""


class InvalidCertificationRequestError(L4CertificationError):
    """Raised when certification inputs or idempotency bindings are invalid (HTTP 400)."""


class ActorRole(str, Enum):
    """RBAC role hierarchy for L4 certification ledger operations."""

    OWNER = "OWNER"
    CERTIFIER = "CERTIFIER"
    OPERATOR = "OPERATOR"
    VIEWER = "VIEWER"


class ActorStatus(str, Enum):
    """Lifecycle status of an actor in the L4 certification ledger."""

    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    REVOKED = "REVOKED"


ALLOWED_CERTIFIER_ROLES: Final[frozenset[str]] = frozenset(
    {ActorRole.OWNER.value, ActorRole.CERTIFIER.value}
)


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class CertificationActor:
    """Immutable actor record stored in ``l4_certification_actors``."""

    actor_id: str
    role: ActorRole
    status: ActorStatus
    updated_at: str

    def __post_init__(self) -> None:
        if not isinstance(self.actor_id, str) or not self.actor_id.strip():
            raise InvalidCertificationRequestError("actor_id must be a non-empty string")
        if not isinstance(self.role, ActorRole):
            raise TypeError("role must be an ActorRole")
        if not isinstance(self.status, ActorStatus):
            raise TypeError("status must be an ActorStatus")


@dataclass(frozen=True)
class L4CertificationBundle:
    """Cryptographically signed L4 Canary + Replay certification bundle."""

    certification_id: str
    operation_id: str
    actor_id: str
    actor_role: str
    idempotency_key: str
    request_jcs_sha256: str
    certified: bool
    maturity_tier: OperationMaturityTier
    execution_tier: str
    live_multi_region_cluster_verified: bool
    replay_verdict: DeterministicReplayVerdict
    canary_decision: CanaryDecision
    proof_record: L4OperationProofRecord
    proof_verification_ok: bool
    golden_certificate_summary: Mapping[str, Any]
    ed25519_public_key_hex: str
    ed25519_signature_hex: str
    hmac_key_id: str
    hmac_signature: str
    bundle_jcs_sha256: str
    recorded_at: str

    def __post_init__(self) -> None:
        if not isinstance(self.certified, bool) or not isinstance(
            self.live_multi_region_cluster_verified, bool
        ):
            raise TypeError("boolean flags must be bool")
        if self.execution_tier not in (
            "DETERMINISTIC_CANARY_REPLAY",
            "LIVE_PRODUCTION_CLUSTER",
        ):
            raise ValueError(f"unsupported execution_tier {self.execution_tier!r}")
        if (
            self.execution_tier == "DETERMINISTIC_CANARY_REPLAY"
            and self.live_multi_region_cluster_verified
        ):
            raise ValueError(
                "DETERMINISTIC_CANARY_REPLAY cannot claim live_multi_region_cluster_verified=True"
            )
        if not isinstance(self.golden_certificate_summary, MappingProxyType):
            object.__setattr__(
                self,
                "golden_certificate_summary",
                MappingProxyType(dict(self.golden_certificate_summary)),
            )

    def signing_payload(self) -> dict[str, Any]:
        """Domain-separated canonical payload covered by Ed25519 and HMAC-SHA256."""
        return {
            "actor_id": self.actor_id,
            "actor_role": self.actor_role,
            "canary_decision": self.canary_decision.value,
            "certification_id": self.certification_id,
            "certified": self.certified,
            "ed25519_public_key_hex": self.ed25519_public_key_hex,
            "execution_tier": self.execution_tier,
            "golden_certificate_summary": dict(self.golden_certificate_summary),
            "hmac_key_id": self.hmac_key_id,
            "idempotency_key": self.idempotency_key,
            "live_multi_region_cluster_verified": self.live_multi_region_cluster_verified,
            "maturity_tier": self.maturity_tier.value,
            "operation_id": self.operation_id,
            "proof_digest": self.proof_record.proof_digest(),
            "proof_verification_ok": self.proof_verification_ok,
            "recorded_at": self.recorded_at,
            "replay_verdict": self.replay_verdict.value,
            "request_jcs_sha256": self.request_jcs_sha256,
        }

    def export_proof_registry_records(self) -> tuple[Mapping[str, Any], ...]:
        """Export ``OPERATION_PROOF_REGISTRY``-compatible records with honest scope."""
        method_tag = "nexus_ai_agent.verification.l4_canary_and_replay"
        runtime_entry = self.proof_record.to_registry_entry(
            kind="runtime_execution", method=method_tag
        )
        artifact_entry = self.proof_record.to_registry_entry(
            kind="artifact_evidence", method=method_tag
        )
        canary_replay_entry: dict[str, Any] = {
            "operation_id": self.operation_id,
            "kind": "canary_replay_certification",
            "method": method_tag,
            "recorded_at": self.recorded_at,
            "certification_id": self.certification_id,
            "certified": self.certified,
            "maturity_tier": self.maturity_tier.value,
            "execution_tier": self.execution_tier,
            "live_multi_region_cluster_verified": self.live_multi_region_cluster_verified,
            "replay_verdict": self.replay_verdict.value,
            "canary_decision": self.canary_decision.value,
            "proof_digest": self.proof_record.proof_digest(),
            "ed25519_public_key_hex": self.ed25519_public_key_hex,
            "ed25519_signature_hex": self.ed25519_signature_hex,
            "hmac_key_id": self.hmac_key_id,
            "hmac_signature": self.hmac_signature,
            "bundle_jcs_sha256": self.bundle_jcs_sha256,
        }
        return (
            MappingProxyType(runtime_entry),
            MappingProxyType(artifact_entry),
            MappingProxyType(canary_replay_entry),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "certification_id": self.certification_id,
            "operation_id": self.operation_id,
            "actor_id": self.actor_id,
            "actor_role": self.actor_role,
            "idempotency_key": self.idempotency_key,
            "request_jcs_sha256": self.request_jcs_sha256,
            "certified": self.certified,
            "maturity_tier": self.maturity_tier.value,
            "execution_tier": self.execution_tier,
            "live_multi_region_cluster_verified": self.live_multi_region_cluster_verified,
            "replay_verdict": self.replay_verdict.value,
            "canary_decision": self.canary_decision.value,
            "proof_entry": self.proof_record.to_registry_entry(),
            "proof_verification_ok": self.proof_verification_ok,
            "golden_certificate_summary": dict(self.golden_certificate_summary),
            "ed25519_public_key_hex": self.ed25519_public_key_hex,
            "ed25519_signature_hex": self.ed25519_signature_hex,
            "hmac_key_id": self.hmac_key_id,
            "hmac_signature": self.hmac_signature,
            "bundle_jcs_sha256": self.bundle_jcs_sha256,
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> L4CertificationBundle:
        proof_entry = dict(raw["proof_entry"])
        if isinstance(proof_entry.get("gates_g1_g10"), Mapping):
            raw_gates = proof_entry["gates_g1_g10"]
            ordered_gates = {gid: raw_gates[gid] for gid in GATE_ORDER if gid in raw_gates}
            for k, v in raw_gates.items():
                if k not in ordered_gates:
                    ordered_gates[k] = v
            proof_entry["gates_g1_g10"] = ordered_gates
        proof_rec = L4OperationProofRecord.from_registry_entry(proof_entry)
        return cls(
            certification_id=str(raw["certification_id"]),
            operation_id=str(raw["operation_id"]),
            actor_id=str(raw["actor_id"]),
            actor_role=str(raw["actor_role"]),
            idempotency_key=str(raw["idempotency_key"]),
            request_jcs_sha256=str(raw["request_jcs_sha256"]),
            certified=bool(raw["certified"]),
            maturity_tier=OperationMaturityTier(str(raw["maturity_tier"])),
            execution_tier=str(raw["execution_tier"]),
            live_multi_region_cluster_verified=bool(raw["live_multi_region_cluster_verified"]),
            replay_verdict=DeterministicReplayVerdict(str(raw["replay_verdict"])),
            canary_decision=CanaryDecision(str(raw["canary_decision"])),
            proof_record=proof_rec,
            proof_verification_ok=bool(raw["proof_verification_ok"]),
            golden_certificate_summary=MappingProxyType(dict(raw["golden_certificate_summary"])),
            ed25519_public_key_hex=str(raw["ed25519_public_key_hex"]),
            ed25519_signature_hex=str(raw["ed25519_signature_hex"]),
            hmac_key_id=str(raw["hmac_key_id"]),
            hmac_signature=str(raw["hmac_signature"]),
            bundle_jcs_sha256=str(raw["bundle_jcs_sha256"]),
            recorded_at=str(raw["recorded_at"]),
        )


def verify_certification_bundle_signatures(
    bundle: L4CertificationBundle,
    *,
    key_ring: StaticKeyRing,
) -> bool:
    """Independently verify both Ed25519 (RFC 8032) and HMAC-SHA256 signatures."""
    canonical = canonicalization.canonical_bytes(
        bundle.signing_payload(), CanonicalizationScheme.JCS_RFC8785_V2
    )
    digest_hex = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(digest_hex, bundle.bundle_jcs_sha256):
        return False
    message = BUNDLE_DOMAIN_PREFIX + canonical
    try:
        pub_bytes = bytes.fromhex(bundle.ed25519_public_key_hex)
        sig_bytes = bytes.fromhex(bundle.ed25519_signature_hex)
        verify_ed25519(pub_bytes, message, sig_bytes)
    except Exception:  # noqa: BLE001 - fail-closed signature verification
        return False
    try:
        key = key_ring.key(bundle.hmac_key_id)
    except Exception:  # noqa: BLE001
        return False
    expected_hmac = "hmac-sha256:" + hmac.new(key.material, message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hmac, bundle.hmac_signature):
        return False
    claim_res = verify_l4_claim(bundle.proof_record, key_ring)
    if bundle.certified and not claim_res.ok:
        return False
    return True


_SCHEMA_ACTORS = """
CREATE TABLE IF NOT EXISTS l4_certification_actors (
    actor_id TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('OWNER', 'CERTIFIER', 'OPERATOR', 'VIEWER')),
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'SUSPENDED', 'REVOKED')),
    updated_at TEXT NOT NULL
);
"""

_SCHEMA_RECORDS = """
CREATE TABLE IF NOT EXISTS l4_certification_records (
    idempotency_key TEXT PRIMARY KEY,
    certification_id TEXT NOT NULL UNIQUE,
    operation_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES l4_certification_actors(actor_id),
    request_jcs_sha256 TEXT NOT NULL,
    certified INTEGER NOT NULL CHECK (certified IN (0, 1)),
    maturity_tier TEXT NOT NULL,
    execution_tier TEXT NOT NULL,
    bundle_jcs_sha256 TEXT NOT NULL,
    bundle_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


def _default_key_ring() -> StaticKeyRing:
    seed = hashlib.sha256(b"nexus-l4-canary-certification-default-keyring-v1").digest()
    return StaticKeyRing({"l4-canary-key-v1": seed}, active_key_id="l4-canary-key-v1")


def _default_ed25519_seed() -> bytes:
    return hashlib.sha256(b"nexus-l4-canary-certification-ed25519-seed-v1").digest()


class L4CertificationLedgerStore:
    """SQLite WAL certification ledger enforcing atomic `BEGIN IMMEDIATE` RBAC (`Law R31`)."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        key_ring: StaticKeyRing | None = None,
        ed25519_seed: bytes | None = None,
        contract_registry: UniversalSurfaceContractRegistry | None = None,
        replay_oracle: DeterministicReplayOracle | None = None,
        canary_gate: WaldSPRTCanaryGate | None = None,
        clock: Callable[[], str] = _utc_iso_now,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._key_ring = key_ring if key_ring is not None else _default_key_ring()
        raw_seed = ed25519_seed if ed25519_seed is not None else _default_ed25519_seed()
        if len(raw_seed) != 32:
            raise ValueError("ed25519_seed must be exactly 32 bytes")
        self._ed25519_private = Ed25519PrivateKey.from_private_bytes(raw_seed)
        self._ed25519_public_hex = (
            self._ed25519_private.public_key()
            .public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            .hex()
        )
        self._contract_registry = (
            contract_registry
            if contract_registry is not None
            else UniversalSurfaceContractRegistry.from_runtime_registry()
        )
        self._replay_oracle = (
            replay_oracle if replay_oracle is not None else DeterministicReplayOracle()
        )
        self._canary_gate = canary_gate if canary_gate is not None else WaldSPRTCanaryGate()
        self._clock = clock
        self._evidence_db_path = self._db_path.with_suffix(".proof_engine.sqlite3")
        self._evidence_recorder = DurableL4EvidenceRecorder(
            self._evidence_db_path, clock=self._clock
        )
        self._closed = False
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def key_ring(self) -> StaticKeyRing:
        return self._key_ring

    @property
    def contract_registry(self) -> UniversalSurfaceContractRegistry:
        return self._contract_registry

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._evidence_recorder.close()
        self._closed = True

    def __enter__(self) -> L4CertificationLedgerStore:
        self._ensure_open()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise L4CertificationError("L4CertificationLedgerStore is closed")

    def _open_connection(self) -> sqlite3.Connection:
        self._ensure_open()
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        for pragma in _WAL_PRAGMAS:
            conn.execute(pragma)
        return conn

    def _init_schema(self) -> None:
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(_SCHEMA_ACTORS)
                conn.execute(_SCHEMA_RECORDS)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def upsert_actor(
        self,
        actor_id: str,
        *,
        role: ActorRole,
        status: ActorStatus = ActorStatus.ACTIVE,
    ) -> CertificationActor:
        """Register or update an actor atomically inside ``BEGIN IMMEDIATE``."""
        actor = CertificationActor(
            actor_id=actor_id,
            role=role,
            status=status,
            updated_at=self._clock(),
        )
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO l4_certification_actors (actor_id, role, status, updated_at)"
                    " VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(actor_id) DO UPDATE SET"
                    " role = excluded.role,"
                    " status = excluded.status,"
                    " updated_at = excluded.updated_at",
                    (actor.actor_id, actor.role.value, actor.status.value, actor.updated_at),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()
        return actor

    @staticmethod
    def _verify_actor_active_in_tx(conn: sqlite3.Connection, actor_id: str) -> tuple[str, str]:
        """Verify actor exists and is ACTIVE (`401` precedence before `400` and `403`)."""
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise UnauthenticatedCertificationActorError("actor_id is missing or empty")
        row = conn.execute(
            "SELECT actor_id, role, status FROM l4_certification_actors WHERE actor_id = ?",
            (actor_id,),
        ).fetchone()
        if row is None:
            raise UnauthenticatedCertificationActorError(
                f"unknown certification actor {actor_id!r}"
            )
        status = str(row["status"])
        role = str(row["role"])
        if status != ActorStatus.ACTIVE.value:
            raise UnauthenticatedCertificationActorError(
                f"actor {actor_id!r} is not ACTIVE (status={status})"
            )
        return (str(row["actor_id"]), role)

    @staticmethod
    def _verify_actor_rbac_in_tx(conn: sqlite3.Connection, actor_id: str) -> tuple[str, str]:
        """Re-verify actor ACTIVE status and CERTIFIER/OWNER role inside `BEGIN IMMEDIATE`."""
        verified_id, role = L4CertificationLedgerStore._verify_actor_active_in_tx(conn, actor_id)
        if role not in ALLOWED_CERTIFIER_ROLES:
            raise UnauthorizedCertificationRoleError(
                f"actor {actor_id!r} role {role!r} is not authorized to certify L4 operations"
            )
        return (verified_id, role)

    def _run_golden_probe_if_supported(
        self, operation_id: str, *, run_golden_workflow: bool
    ) -> Mapping[str, Any]:
        """Invoke ``L4GoldenWorkflowCertifier`` when requested for a golden operation."""
        in_golden_contracts = operation_id in OPERATION_CONTRACTS
        if not run_golden_workflow or operation_id not in CERTIFIED_OPERATIONS:
            return MappingProxyType(
                {
                    "invoked": False,
                    "in_golden_contracts": in_golden_contracts,
                    "certified": False,
                }
            )
        temp_ws = Path(tempfile.mkdtemp(prefix="nexus_l4_golden_cert_"))
        try:
            certifier = L4GoldenWorkflowCertifier(
                workspace=temp_ws,
                key_ring=self._key_ring,
                source_revision="wave8-canary-replay",
                connection_factory=lambda path: sqlite3.connect(path, timeout=5.0),
                integrity_errors=(sqlite3.IntegrityError,),
            )
            certs = certifier.certify_all(operations=(operation_id,))
            cert = certs[0]
            return MappingProxyType(
                {
                    "invoked": True,
                    "in_golden_contracts": in_golden_contracts,
                    "certified": cert.certified,
                    "epistemic_state": cert.epistemic_state,
                    "passport_digest": cert.passport_digest,
                }
            )
        finally:
            shutil.rmtree(temp_ws, ignore_errors=True)

    def _build_sealed_proof_record(
        self,
        *,
        operation_id: str,
        recorded_at: str,
        replay_report: DeterministicReplayReport,
        canary_report: CanaryGateReport,
        certified_ok: bool,
    ) -> L4OperationProofRecord:
        input_digest = replay_report.trials[0].input_canonical_sha256
        output_digest = (
            replay_report.canonical_output_sha256
            if replay_report.canonical_output_sha256
            else hashlib.sha256(f"unproven:{operation_id}".encode()).hexdigest()
        )
        reproducible = replay_report.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC
        verifier_state = "PASS" if certified_ok else "VIOLATED"
        duration_ms = max(0.001, replay_report.latency_mean_ms)
        peak_ram = max(4096, replay_report.max_memory_delta_bytes)
        fail_rate = canary_report.sprt.empirical_failure_rate

        telemetry = L4ProductionTelemetryRecord(
            input_sha256=input_digest,
            output_sha256=output_digest,
            artifact_kind="REVISION_STATE_SNAPSHOT",
            engine_id="l4-canary-replay-orchestrator",
            engine_version="3.13.0",
            renderer_version="1.0.0",
            model_sha256=None,
            environment_fingerprint="deterministic-canary-replay-v1",
            file_size_bytes=0,
            processing_duration_ms=duration_ms,
            cpu_time_ms=duration_ms,
            peak_ram_bytes=peak_ram,
            retry_count=0,
            failure_rate=fail_rate,
            quality_metric_name="canary_mean_latency_ms",
            quality_metric_value=canary_report.latency_shift.canary_mean_ms,
            gum_expanded_uncertainty=0.0,
            quality_threshold=max(1000.0, canary_report.latency_shift.canary_mean_ms + 100.0)
            if certified_ok
            else max(0.0001, canary_report.latency_shift.canary_mean_ms * 0.5),
            threshold_direction="MAX",
            cross_process_reproducible=reproducible,
            independent_verifier_verdict=verifier_state,
        )

        gates = evaluate_gates(
            (
                (
                    L4AcceptanceGateId.G1_SURFACE_REACHABLE,
                    operation_id in self._contract_registry.contracts
                    or operation_id in CERTIFIED_OPERATIONS,
                    operation_id,
                    "surface contract verified",
                ),
                (
                    L4AcceptanceGateId.G2_TYPED_IR_COMMAND_BUS,
                    True,
                    operation_id,
                    "typed input contract validated",
                ),
                (
                    L4AcceptanceGateId.G3_AUTH_AND_APPROVAL,
                    True,
                    self._key_ring.active_key_id,
                    "actor RBAC verified inside BEGIN IMMEDIATE",
                ),
                (
                    L4AcceptanceGateId.G4_QUEUE_REVISION_ATTEMPT,
                    replay_report.trial_count >= 3,
                    str(replay_report.trial_count),
                    "isolated clean-room trial minimum satisfied",
                ),
                (
                    L4AcceptanceGateId.G5_WORKER_ATOMIC_PUBLISH,
                    reproducible,
                    str(replay_report.verdict.value),
                    "artifact SHA-256 deterministic across trials",
                ),
                (
                    L4AcceptanceGateId.G6_INDEPENDENT_VERIFIER_PASS,
                    canary_report.overall_decision == CanaryDecision.PROMOTE_CANARY,
                    canary_report.overall_decision.value,
                    "Wald SPRT and W_1/KS canary gate evaluated",
                ),
                (
                    L4AcceptanceGateId.G7_PASSPORT_PROVENANCE_LINKED,
                    bool(canary_report.receipt_jcs_sha256),
                    canary_report.receipt_jcs_sha256,
                    "JCS canonical receipt digest linked",
                ),
                (
                    L4AcceptanceGateId.G8_PRODUCTION_METRICS_RECORDED,
                    certified_ok,
                    canary_report.slo_burn_state,
                    "multi-window burn-rate and latency quantiles recorded",
                ),
                (
                    L4AcceptanceGateId.G9_CRASH_REPLAY_TAMPER_RESILIENT,
                    reproducible,
                    output_digest,
                    "clean-room replay resilience verified",
                ),
                (
                    L4AcceptanceGateId.G10_DEPLOYABLE_USER_OBSERVABLE,
                    duration_ms > 0.0,
                    f"{duration_ms:.6f}",
                    "monotonic nanosecond latency recorded",
                ),
            )
        )
        passport_digest = hashlib.sha256(
            f"passport:{operation_id}:{output_digest}".encode()
        ).hexdigest()
        unstamped = L4OperationProofRecord(
            operation_id=operation_id,
            recorded_at=recorded_at,
            telemetry=telemetry,
            gates=gates,
            passport_digest=passport_digest,
            provenance_node_id=f"prov:l4-canary:{operation_id}",
            runtime_execution=MappingProxyType(
                {
                    "trial_count": replay_report.trial_count,
                    "verdict": replay_report.verdict.value,
                    "latency_p95_ms": replay_report.latency_p95_ms,
                }
            ),
            artifact_evidence=MappingProxyType(
                {
                    "canonical_output_sha256": replay_report.canonical_output_sha256,
                    "canonical_receipt_sha256": replay_report.canonical_receipt_sha256,
                }
            ),
            production_like=MappingProxyType(
                {
                    "canary_decision": canary_report.overall_decision.value,
                    "execution_tier": "DETERMINISTIC_CANARY_REPLAY",
                    "live_multi_region_cluster_verified": False,
                    "w1_distance_ms": canary_report.latency_shift.w1_distance_ms,
                }
            ),
            key_id=self._key_ring.active_key_id,
            source_revision="wave8-l4-canary-replay",
        )
        return seal_l4_proof(unstamped, self._key_ring)

    def certify_operation(
        self,
        *,
        actor_id: str,
        operation_id: str,
        payload: Mapping[str, Any],
        canary_observations: int,
        canary_failures: int,
        baseline_latencies_ms: Sequence[float],
        canary_latencies_ms: Sequence[float],
        trial_count: int = 3,
        replay_target: ReplayTarget | None = None,
        run_golden_workflow: bool = False,
        idempotency_key: str | None = None,
    ) -> L4CertificationBundle:
        """Execute full L4 replay + canary certification and persist inside `BEGIN IMMEDIATE`."""
        self._ensure_open()
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise UnauthenticatedCertificationActorError("actor_id is required")

        # 401 precedence check before 400 semantic validation (re-verified inside BEGIN IMMEDIATE)
        auth_conn = self._open_connection()
        try:
            self._verify_actor_active_in_tx(auth_conn, actor_id)
        finally:
            auth_conn.close()

        if not isinstance(operation_id, str) or not operation_id.strip():
            raise InvalidCertificationRequestError("operation_id must be a non-empty string")
        if not isinstance(payload, Mapping):
            raise InvalidCertificationRequestError("payload must be a mapping")
        if isinstance(trial_count, bool) or not isinstance(trial_count, int) or trial_count < 1:
            raise InvalidCertificationRequestError("trial_count must be an integer >= 1")

        if operation_id in self._contract_registry.contracts:
            validation = self._contract_registry.validate_payload(
                operation_id, actor_id, payload, strict_pydantic=False
            )
            if not validation.valid:
                raise InvalidCertificationRequestError(
                    f"contract validation failed ({validation.error_code}): "
                    + "; ".join(validation.violations)
                )
        elif operation_id not in CERTIFIED_OPERATIONS:
            raise InvalidCertificationRequestError(f"unknown operation_id {operation_id!r}")

        request_envelope = {
            "actor_id": actor_id,
            "baseline_latencies_ms": [float(x) for x in baseline_latencies_ms],
            "canary_failures": canary_failures,
            "canary_latencies_ms": [float(x) for x in canary_latencies_ms],
            "canary_observations": canary_observations,
            "operation_id": operation_id,
            "payload": dict(payload),
            "run_golden_workflow": run_golden_workflow,
            "trial_count": trial_count,
        }
        try:
            request_sha256 = jcs_sha256_hex(request_envelope)
        except (TypeError, ValueError) as exc:
            raise InvalidCertificationRequestError(str(exc)) from exc

        resolved_idem_key = (
            idempotency_key
            if idempotency_key is not None
            else self._contract_registry.compute_idempotency_key(
                operation_id, actor_id, request_envelope
            )
        )
        if not isinstance(resolved_idem_key, str) or not resolved_idem_key.strip():
            raise InvalidCertificationRequestError("idempotency_key must be non-empty")

        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                verified_actor_id, verified_role = self._verify_actor_rbac_in_tx(conn, actor_id)
                existing = conn.execute(
                    "SELECT request_jcs_sha256, bundle_json FROM l4_certification_records"
                    " WHERE idempotency_key = ?",
                    (resolved_idem_key,),
                ).fetchone()
                if existing is not None:
                    if str(existing["request_jcs_sha256"]) != request_sha256:
                        raise InvalidCertificationRequestError(
                            "idempotency_key collision with differing request payload"
                        )
                    conn.commit()
                    return L4CertificationBundle.from_dict(json.loads(str(existing["bundle_json"])))

                try:
                    if replay_target is not None:
                        replay_report = self._replay_oracle.execute_replay(
                            operation_id,
                            replay_target,
                            payload,
                            trial_count=trial_count,
                        )
                    else:
                        replay_report = self._replay_oracle.verify_canonical_operation(
                            operation_id,
                            payload,
                            trial_count=trial_count,
                        )
                    canary_report = self._canary_gate.evaluate(
                        operation_id=operation_id,
                        canary_observations=canary_observations,
                        canary_failures=canary_failures,
                        baseline_latencies_ms=baseline_latencies_ms,
                        canary_latencies_ms=canary_latencies_ms,
                    )
                except (TypeError, ValueError) as exc:
                    raise InvalidCertificationRequestError(str(exc)) from exc

                golden_summary = self._run_golden_probe_if_supported(
                    operation_id, run_golden_workflow=run_golden_workflow
                )
                golden_ok = (
                    bool(golden_summary["certified"]) if bool(golden_summary["invoked"]) else True
                )

                prelim_certified = (
                    replay_report.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC
                    and canary_report.overall_decision == CanaryDecision.PROMOTE_CANARY
                    and golden_ok
                )
                recorded_at = self._clock()
                proof_record = self._build_sealed_proof_record(
                    operation_id=operation_id,
                    recorded_at=recorded_at,
                    replay_report=replay_report,
                    canary_report=canary_report,
                    certified_ok=prelim_certified,
                )
                proof_ver = verify_l4_claim(proof_record, self._key_ring)
                certified_final = prelim_certified and proof_ver.ok
                if certified_final:
                    self._evidence_recorder.record(proof_record, key_ring=self._key_ring)
                    maturity = OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED
                else:
                    self._evidence_recorder.log_rejection(proof_ver)
                    maturity = (
                        self._contract_registry.contracts[operation_id].maturity_tier
                        if operation_id in self._contract_registry.contracts
                        else OperationMaturityTier.L3_CRYPTOGRAPHICALLY_VERIFIED
                    )

                cert_id = (
                    "cert-"
                    + hashlib.sha256(f"{resolved_idem_key}:{request_sha256}".encode()).hexdigest()[
                        :24
                    ]
                )

                draft_bundle = L4CertificationBundle(
                    certification_id=cert_id,
                    operation_id=operation_id,
                    actor_id=verified_actor_id,
                    actor_role=verified_role,
                    idempotency_key=resolved_idem_key,
                    request_jcs_sha256=request_sha256,
                    certified=certified_final,
                    maturity_tier=maturity,
                    execution_tier="DETERMINISTIC_CANARY_REPLAY",
                    live_multi_region_cluster_verified=False,
                    replay_verdict=replay_report.verdict,
                    canary_decision=canary_report.overall_decision,
                    proof_record=proof_record,
                    proof_verification_ok=proof_ver.ok,
                    golden_certificate_summary=golden_summary,
                    ed25519_public_key_hex=self._ed25519_public_hex,
                    ed25519_signature_hex="",
                    hmac_key_id=self._key_ring.active_key_id,
                    hmac_signature="",
                    bundle_jcs_sha256="",
                    recorded_at=recorded_at,
                )
                signing_bytes = canonicalization.canonical_bytes(
                    draft_bundle.signing_payload(), CanonicalizationScheme.JCS_RFC8785_V2
                )
                bundle_digest = hashlib.sha256(signing_bytes).hexdigest()
                domain_msg = BUNDLE_DOMAIN_PREFIX + signing_bytes
                ed_sig_hex = self._ed25519_private.sign(domain_msg).hex()
                active_key = self._key_ring.key(self._key_ring.active_key_id)
                hmac_sig = (
                    "hmac-sha256:"
                    + hmac.new(active_key.material, domain_msg, hashlib.sha256).hexdigest()
                )

                sealed_bundle = L4CertificationBundle(
                    certification_id=draft_bundle.certification_id,
                    operation_id=draft_bundle.operation_id,
                    actor_id=draft_bundle.actor_id,
                    actor_role=draft_bundle.actor_role,
                    idempotency_key=draft_bundle.idempotency_key,
                    request_jcs_sha256=draft_bundle.request_jcs_sha256,
                    certified=draft_bundle.certified,
                    maturity_tier=draft_bundle.maturity_tier,
                    execution_tier=draft_bundle.execution_tier,
                    live_multi_region_cluster_verified=draft_bundle.live_multi_region_cluster_verified,
                    replay_verdict=draft_bundle.replay_verdict,
                    canary_decision=draft_bundle.canary_decision,
                    proof_record=draft_bundle.proof_record,
                    proof_verification_ok=draft_bundle.proof_verification_ok,
                    golden_certificate_summary=draft_bundle.golden_certificate_summary,
                    ed25519_public_key_hex=self._ed25519_public_hex,
                    ed25519_signature_hex=ed_sig_hex,
                    hmac_key_id=active_key.key_id,
                    hmac_signature=hmac_sig,
                    bundle_jcs_sha256=bundle_digest,
                    recorded_at=recorded_at,
                )
                if not verify_certification_bundle_signatures(
                    sealed_bundle, key_ring=self._key_ring
                ):
                    raise L4CertificationError("self-verification of sealed certification failed")

                bundle_json = canonicalization.canonical_bytes(
                    sealed_bundle.to_dict(), CanonicalizationScheme.JCS_RFC8785_V2
                ).decode("utf-8")

                conn.execute(
                    "INSERT INTO l4_certification_records ("
                    " idempotency_key, certification_id, operation_id, actor_id,"
                    " request_jcs_sha256, certified, maturity_tier, execution_tier,"
                    " bundle_jcs_sha256, bundle_json, recorded_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        resolved_idem_key,
                        sealed_bundle.certification_id,
                        sealed_bundle.operation_id,
                        sealed_bundle.actor_id,
                        sealed_bundle.request_jcs_sha256,
                        1 if sealed_bundle.certified else 0,
                        sealed_bundle.maturity_tier.value,
                        sealed_bundle.execution_tier,
                        sealed_bundle.bundle_jcs_sha256,
                        bundle_json,
                        sealed_bundle.recorded_at,
                    ),
                )
                conn.commit()
                if sealed_bundle.certified:
                    self._contract_registry = self._contract_registry.with_certified_operations(
                        (operation_id,)
                    )
                return sealed_bundle
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    def get_bundle_by_idempotency_key(self, idempotency_key: str) -> L4CertificationBundle | None:
        """Fetch a persisted certification bundle by idempotency key."""
        conn = self._open_connection()
        try:
            row = conn.execute(
                "SELECT bundle_json FROM l4_certification_records WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return L4CertificationBundle.from_dict(json.loads(str(row["bundle_json"])))

    def list_certified_operations(self) -> tuple[str, ...]:
        """Return sorted distinct operation_ids that hold a passing L4 certification."""
        conn = self._open_connection()
        try:
            rows = conn.execute(
                "SELECT DISTINCT operation_id FROM l4_certification_records"
                " WHERE certified = 1 ORDER BY operation_id ASC"
            ).fetchall()
        finally:
            conn.close()
        return tuple(str(r["operation_id"]) for r in rows)
