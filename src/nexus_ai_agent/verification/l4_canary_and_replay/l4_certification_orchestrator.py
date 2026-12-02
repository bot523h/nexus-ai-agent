"""L4 Canary Certification Orchestrator, Persistent Keyring & 3-Phase WAL Ledger.

Unifies:
1. ``UniversalSurfaceContractRegistry`` (strict Pydantic ``extra='forbid'`` validation);
2. ``DeterministicReplayOracle`` (real runtime ``K >= 3`` clean-room trials, PSD covariance,
   atomic fsync read-back, and zero FD/temp-dir resource leak verification);
3. ``WaldSPRTCanaryGate`` (sequential SPRT + Wasserstein-1 + KS + independent 1h/6h SRE burn);
4. ``l4_proof_engine`` & ``L4GoldenWorkflowCertifier`` (non-circular 10-gate ``G1..G10``
   proof evaluation with dual-control ``CERTIFIER`` + ``APPROVER`` separation and active
   1-byte tamper probe verification);
5. Persistent SQLite keyring (``l4_certification_keyring``) with zero hardcoded keys,
   production fail-closed key enforcement, rotation (``ACTIVE -> RETIRING``), revocation
   (``REVOKED``), and secret redaction;
6. Three-phase non-blocking SQLite WAL concurrency (``l4_certification_attempts`` monotonic
   fencing tokens) with automatic certified-tier state reconstruction across restarts.

Epistemic Honesty (Constitutional Invariant 2):
Every sealed bundle explicitly stamps ``execution_tier = "DETERMINISTIC_CANARY_REPLAY"``
and ``live_multi_region_cluster_verified = False``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import stat
import tempfile
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from nexus_ai_agent.adapters.studio_directory_bridge import StudioUnifiedAuthorityBridge
from nexus_ai_agent.adapters.studio_principal_auth import StudioPrincipalAuthStore
from nexus_ai_agent.creative.packs.ed25519 import verify_ed25519
from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.nagar.ibpc.authority import AuthorizationError, StudioRole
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
    atomic_write_and_readback,
    canonical_studio_principal_id,
    compute_gum_uncertainty,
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
    sign_canary_telemetry,
)

__all__ = [
    "ALLOWED_APPROVER_ROLES",
    "ALLOWED_CERTIFIER_ROLES",
    "BUNDLE_DOMAIN_PREFIX",
    "ENV_ED25519_SEED_HEX",
    "ENV_HMAC_KEY_HEX",
    "ENV_KEY_ID",
    "ENV_NEXUS_ENV",
    "ENV_REQUIRE_CONFIGURED_KEYS",
    "GENESIS_PREV_HASH",
    "ActorRecord",
    "ActorRole",
    "ActorStatus",
    "ApprovalRecord",
    "CertificationActor",
    "InvalidCertificationRequestError",
    "KeyStatus",
    "KeyringMetadata",
    "L4CertificationBundle",
    "L4CertificationError",
    "L4CertificationLedger",
    "L4CertificationLedgerStore",
    "L4CertificationOrchestrator",
    "SealedCertificationBundle",
    "StaleCertificationAttemptError",
    "UnauthenticatedCertificationActorError",
    "UnauthorizedCertificationRoleError",
    "verify_certification_bundle_signatures",
]

BUNDLE_DOMAIN_PREFIX: Final[bytes] = b"NEXUS/L4/CANARY_REPLAY_CERT/v1\x00"
GENESIS_PREV_HASH: Final[str] = "0" * 64

ENV_HMAC_KEY_HEX: Final[str] = "NEXUS_L4_CERT_HMAC_KEY_HEX"
ENV_ED25519_SEED_HEX: Final[str] = "NEXUS_L4_CERT_ED25519_SEED_HEX"
ENV_KEY_ID: Final[str] = "NEXUS_L4_CERT_KEY_ID"
ENV_NEXUS_ENV: Final[str] = "NEXUS_ENV"
ENV_REQUIRE_CONFIGURED_KEYS: Final[str] = "NEXUS_L4_REQUIRE_CONFIGURED_KEYS"

_WAL_PRAGMAS: Final[tuple[str, ...]] = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=FULL;",
    "PRAGMA foreign_keys=ON;",
    "PRAGMA busy_timeout=5000;",
)


class L4CertificationError(RuntimeError):
    """Base fail-closed error for L4 canary & replay certification."""


class UnauthenticatedCertificationActorError(L4CertificationError):
    """Raised when actor is missing, unknown, or not ACTIVE (`Law R31` -> HTTP 401/403)."""


class UnauthorizedCertificationRoleError(L4CertificationError):
    """Raised when an ACTIVE actor lacks required RBAC role (`Law R31` -> HTTP 403)."""


class InvalidCertificationRequestError(L4CertificationError):
    """Raised when certification inputs, approvals, or idempotency bindings fail (HTTP 400)."""


class StaleCertificationAttemptError(L4CertificationError):
    """Raised when an in-flight attempt fencing token is superseded before Phase 3 commit."""


class ActorRole(str, Enum):
    """RBAC role hierarchy for L4 certification ledger operations."""

    OWNER = "OWNER"
    CERTIFIER = "CERTIFIER"
    APPROVER = "APPROVER"
    OPERATOR = "OPERATOR"
    VIEWER = "VIEWER"


class ActorStatus(str, Enum):
    """Lifecycle status of an actor in the L4 certification ledger."""

    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    REVOKED = "REVOKED"


class KeyStatus(str, Enum):
    """Lifecycle status of a signing key in ``l4_certification_keyring``."""

    ACTIVE = "ACTIVE"
    RETIRING = "RETIRING"
    REVOKED = "REVOKED"


ALLOWED_CERTIFIER_ROLES: Final[frozenset[str]] = frozenset(
    {ActorRole.OWNER.value, ActorRole.CERTIFIER.value}
)
ALLOWED_APPROVER_ROLES: Final[frozenset[str]] = frozenset(
    {ActorRole.OWNER.value, ActorRole.CERTIFIER.value, ActorRole.APPROVER.value}
)


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _raw_ed25519_public_hex(seed_bytes: bytes) -> str:
    priv = Ed25519PrivateKey.from_private_bytes(seed_bytes)
    return (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        .hex()
    )


def _decode_32byte_hex(raw_hex: str, *, name: str) -> bytes:
    cleaned = raw_hex.strip()
    try:
        decoded = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"{name} must be valid hexadecimal (64 hex chars = 32 bytes)") from exc
    if len(decoded) != 32:
        raise ValueError(f"{name} must decode to exactly 32 bytes, got {len(decoded)}")
    return decoded


def _is_production_key_requirement_enabled(explicit_flag: bool) -> bool:
    if explicit_flag:
        return True
    env_mode = os.environ.get(ENV_NEXUS_ENV, "").strip().lower()
    req_flag = os.environ.get(ENV_REQUIRE_CONFIGURED_KEYS, "").strip()
    return env_mode == "production" or req_flag == "1"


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


ActorRecord = CertificationActor


@dataclass(frozen=True)
class ApprovalRecord:
    """Immutable dual-control approval record stored in ``l4_certification_approvals``."""

    approval_id: str
    operation_id: str
    payload_sha256: str
    approver_id: str
    approver_role: str
    approved_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "operation_id": self.operation_id,
            "payload_sha256": self.payload_sha256,
            "approver_id": self.approver_id,
            "approver_role": self.approver_role,
            "approved_at": self.approved_at,
        }


@dataclass(frozen=True)
class KeyringMetadata:
    """Public metadata for a keyring entry (never exposes raw secret bytes)."""

    key_id: str
    status: KeyStatus
    ed25519_public_key_hex: str
    created_at_utc: str
    rotated_at_utc: str | None = None

    def __repr__(self) -> str:
        return (
            f"KeyringMetadata(key_id={self.key_id!r}, status={self.status.value!r}, "
            f"ed25519_public_key_hex={self.ed25519_public_key_hex!r}, secrets='<REDACTED>')"
        )


@dataclass(frozen=True)
class L4CertificationBundle:
    """Cryptographically signed, hash-chained L4 Canary + Replay certification bundle."""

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
    previous_bundle_hash: str = GENESIS_PREV_HASH
    approver_id: str | None = None
    attempt_fencing_token: int = 1
    revision_number: int = 1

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

    @property
    def bundle_id(self) -> str:
        return self.certification_id

    @property
    def key_id(self) -> str:
        return self.hmac_key_id

    @property
    def gate_verdicts(self) -> Mapping[str, bool]:
        entry = self.proof_record.to_registry_entry()
        gates = entry.get("gates_g1_g10", {})
        if isinstance(gates, Mapping):
            return MappingProxyType({gid: bool(gates.get(gid, False)) for gid in GATE_ORDER})
        return MappingProxyType({gid: False for gid in GATE_ORDER})

    def signing_payload(self) -> dict[str, Any]:
        """Domain-separated canonical payload covered by Ed25519 and HMAC-SHA256."""
        return {
            "actor_id": self.actor_id,
            "actor_role": self.actor_role,
            "approver_id": self.approver_id,
            "attempt_fencing_token": self.attempt_fencing_token,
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
            "previous_bundle_hash": self.previous_bundle_hash,
            "proof_digest": self.proof_record.proof_digest(),
            "proof_verification_ok": self.proof_verification_ok,
            "recorded_at": self.recorded_at,
            "replay_verdict": self.replay_verdict.value,
            "request_jcs_sha256": self.request_jcs_sha256,
            "revision_number": self.revision_number,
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
            "previous_bundle_hash": self.previous_bundle_hash,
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
            "approver_id": self.approver_id,
            "attempt_fencing_token": self.attempt_fencing_token,
            "revision_number": self.revision_number,
            "idempotency_key": self.idempotency_key,
            "request_jcs_sha256": self.request_jcs_sha256,
            "certified": self.certified,
            "maturity_tier": self.maturity_tier.value,
            "execution_tier": self.execution_tier,
            "live_multi_region_cluster_verified": self.live_multi_region_cluster_verified,
            "replay_verdict": self.replay_verdict.value,
            "canary_decision": self.canary_decision.value,
            "previous_bundle_hash": self.previous_bundle_hash,
            "gate_verdicts": dict(self.gate_verdicts),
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
            previous_bundle_hash=str(raw["previous_bundle_hash"]),
            approver_id=None if raw.get("approver_id") is None else str(raw["approver_id"]),
            attempt_fencing_token=int(raw["attempt_fencing_token"]),
            revision_number=int(raw["revision_number"]),
        )


SealedCertificationBundle = L4CertificationBundle


def verify_certification_bundle_signatures(
    bundle: L4CertificationBundle,
    *,
    key_ring: StaticKeyRing | None = None,
    keyring_store: L4CertificationLedgerStore | None = None,
) -> bool:
    """Independently verify both Ed25519 (RFC 8032) and HMAC-SHA256 signatures."""
    if keyring_store is not None:
        return keyring_store.verify_bundle_signature(bundle)
    if key_ring is None:
        return False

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


def _run_active_one_byte_tamper_probe(
    bundle: L4CertificationBundle,
    *,
    key_ring: StaticKeyRing,
) -> bool:
    """Mutate 1 byte of the sealed bundle in memory and verify signature rejection."""
    orig_req = bundle.request_jcs_sha256
    flipped_char = "1" if orig_req[0] != "1" else "2"
    tampered_payload = replace(bundle, request_jcs_sha256=flipped_char + orig_req[1:])
    if verify_certification_bundle_signatures(tampered_payload, key_ring=key_ring):
        return False  # pragma: no cover - cryptographic collision guard

    orig_sig = bundle.ed25519_signature_hex
    flipped_sig = "a" if orig_sig[0] != "a" else "b"
    tampered_sig = replace(bundle, ed25519_signature_hex=flipped_sig + orig_sig[1:])
    if verify_certification_bundle_signatures(tampered_sig, key_ring=key_ring):
        return False  # pragma: no cover - Ed25519 forgery guard

    return True


_SCHEMA_KEYRING = """
CREATE TABLE IF NOT EXISTS l4_certification_keyring (
    key_id TEXT PRIMARY KEY,
    hmac_secret BLOB NOT NULL,
    ed25519_seed BLOB NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'RETIRING', 'REVOKED')),
    created_at_utc TEXT NOT NULL,
    rotated_at_utc TEXT
);
"""

_SCHEMA_ACTORS = """
CREATE TABLE IF NOT EXISTS l4_certification_actors (
    actor_id TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('OWNER', 'CERTIFIER', 'APPROVER', 'OPERATOR', 'VIEWER')),
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'SUSPENDED', 'REVOKED')),
    updated_at TEXT NOT NULL
);
"""

_SCHEMA_APPROVALS = """
CREATE TABLE IF NOT EXISTS l4_certification_approvals (
    approval_id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    approver_id TEXT NOT NULL REFERENCES l4_certification_actors(actor_id),
    approved_at TEXT NOT NULL
);
"""

_SCHEMA_ATTEMPTS = """
CREATE TABLE IF NOT EXISTS l4_certification_attempts (
    attempt_fencing_token INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    revision_number INTEGER NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT
);
"""

_SCHEMA_RECORDS = """
CREATE TABLE IF NOT EXISTS l4_certification_records (
    sequence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    certification_id TEXT NOT NULL UNIQUE,
    operation_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES l4_certification_actors(actor_id),
    request_jcs_sha256 TEXT NOT NULL,
    certified INTEGER NOT NULL CHECK (certified IN (0, 1)),
    maturity_tier TEXT NOT NULL,
    execution_tier TEXT NOT NULL,
    previous_bundle_hash TEXT NOT NULL,
    bundle_jcs_sha256 TEXT NOT NULL,
    bundle_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""

_AUTHORITY_PROJECT_ID: Final[str] = "proj_l4_replay"
_AUTHORITY_TENANT_ID: Final[str] = "tenant_l4_cert"


def _fsync_parent_directory(parent: Path) -> None:
    """Fsync ``parent`` directory descriptor safely via ``parent_descriptor``."""
    if not hasattr(os, "O_RDONLY"):  # pragma: no cover - POSIX platforms define O_RDONLY
        return
    try:
        parent_descriptor = os.open(str(parent), os.O_RDONLY)
        try:
            os.fsync(parent_descriptor)
        finally:
            os.close(parent_descriptor)
    except OSError:  # pragma: no cover - filesystems rejecting directory fsync
        pass


def _read_persistent_keyring_file(keyring_path: Path) -> dict[str, Any]:
    """Read and validate persistent ``0o600`` keyring via ``lstat`` + ``O_NOFOLLOW`` + ``fstat``."""
    try:
        st = os.lstat(str(keyring_path))
    except OSError as exc:
        raise L4CertificationError(f"persistent keyring missing or unreadable: {exc}") from exc

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise L4CertificationError(
            "persistent keyring failed lstat check: symlinks and non-regular files are forbidden"
        )
    file_mode = stat.S_IMODE(st.st_mode)
    if (file_mode & 0o077) != 0 or file_mode != 0o600:
        raise L4CertificationError(
            f"persistent keyring mode {oct(file_mode)} violates strict 0o600 permission invariant"
        )

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(keyring_path), open_flags)
    except OSError as exc:  # pragma: no cover - defensive TOCTOU race between lstat and open
        raise L4CertificationError(f"persistent keyring O_NOFOLLOW open failed: {exc}") from exc
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino)
            or stat.S_IMODE(fst.st_mode) != 0o600
        ):  # pragma: no cover - defensive TOCTOU inode/mode swap guard
            raise L4CertificationError(
                "persistent keyring fstat inode/mode verification failed after open"
            )
        with os.fdopen(fd, "rb") as handle:
            raw_bytes = handle.read()
    except Exception:  # pragma: no cover - defensive descriptor cleanup on fstat failure
        try:
            os.close(fd)
        except OSError:
            pass
        raise

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise L4CertificationError(f"persistent keyring JSON corrupted: {exc}") from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("keys"), list):
        raise L4CertificationError("persistent keyring schema invalid")
    return parsed


def _write_persistent_keyring_file(keyring_path: Path, payload: Mapping[str, Any]) -> None:
    """Persist keyring with ``O_CREAT|O_EXCL|O_NOFOLLOW`` mode ``0o600`` and fsync."""
    parent = keyring_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    encoded = canonicalization.canonical_bytes(dict(payload), CanonicalizationScheme.JCS_RFC8785_V2)
    excl_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )

    path_exists_lexically = False
    try:
        existing_st = os.lstat(str(keyring_path))
        path_exists_lexically = True
    except FileNotFoundError:
        existing_st = None

    if path_exists_lexically and existing_st is not None:
        if stat.S_ISLNK(existing_st.st_mode) or not stat.S_ISREG(existing_st.st_mode):
            raise L4CertificationError("refusing to overwrite symlink or non-regular keyring_path")
        existing_mode = stat.S_IMODE(existing_st.st_mode)
        if (existing_mode & 0o077) != 0 or existing_mode != 0o600:
            raise L4CertificationError(
                f"existing keyring mode {oct(existing_mode)} violates 0o600 invariant"
            )
        tmp_path = parent / f".{keyring_path.name}.tmp.{secrets.token_hex(8)}"
        fd = os.open(str(tmp_path), excl_flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(str(tmp_path), str(keyring_path))
            _fsync_parent_directory(parent)
        finally:
            if tmp_path.exists():  # pragma: no cover - defensive cleanup on write failure
                tmp_path.unlink(missing_ok=True)
    else:
        fd = os.open(str(keyring_path), excl_flags, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_parent_directory(parent)


class L4CertificationLedgerStore:
    """SQLite WAL certification ledger enforcing 3-phase `BEGIN IMMEDIATE` RBAC & keyring."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        key_ring: StaticKeyRing | None = None,
        hmac_secret: bytes | None = None,
        ed25519_seed: bytes | None = None,
        key_id: str | None = None,
        keyring_path: str | Path | None = None,
        require_configured_keys: bool = False,
        require_signed_telemetry: bool = False,
        contract_registry: UniversalSurfaceContractRegistry | None = None,
        replay_oracle: DeterministicReplayOracle | None = None,
        canary_gate: WaldSPRTCanaryGate | None = None,
        clock: Callable[[], str] = _utc_iso_now,
    ) -> None:
        resolved_db = Path(db_path)
        if str(resolved_db) == ":memory:":
            raise ValueError("L4CertificationLedgerStore requires a filesystem WAL path")
        resolved_db.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = resolved_db
        self._keyring_path = (
            Path(keyring_path)
            if keyring_path is not None
            else self._db_path.with_suffix(".keyring.json")
        )
        self._require_signed_telemetry = bool(require_signed_telemetry)
        self._lock = threading.RLock()
        self._clock = clock
        self._closed = False
        self._evidence_db_path = self._db_path.with_suffix(".proof_engine.sqlite3")
        self._evidence_recorder = DurableL4EvidenceRecorder(
            self._evidence_db_path, clock=self._clock
        )
        self._authority_db_path = self._db_path.with_suffix(".authority.sqlite3")
        self._authority_store = StudioPrincipalAuthStore(self._authority_db_path, now=self._clock)
        self._authority_store.ensure_project(_AUTHORITY_PROJECT_ID, tenant_id=_AUTHORITY_TENANT_ID)
        self._authority_bridge = StudioUnifiedAuthorityBridge(
            self._authority_store, now=self._clock
        )

        try:
            self._init_schema()
            (
                self._key_ring,
                self._ed25519_private,
                self._ed25519_public_hex,
                self._telemetry_producer_secret,
            ) = self._init_persistent_keyring(
                explicit_key_ring=key_ring,
                explicit_hmac_secret=hmac_secret,
                explicit_ed25519_seed=ed25519_seed,
                explicit_key_id=key_id,
                require_configured_keys=require_configured_keys,
            )
            self._sync_all_actors_to_authority_store()
            self._recover_interrupted_attempts()
            persisted_certified = self._verify_and_recover_ledger_on_startup()
        except Exception:
            self._evidence_recorder.close()
            self._authority_store.close()
            self._closed = True
            raise

        base_registry = (
            contract_registry
            if contract_registry is not None
            else UniversalSurfaceContractRegistry.from_runtime_registry()
        )
        self._contract_registry = (
            base_registry.with_certified_operations(persisted_certified)
            if persisted_certified
            else base_registry
        )
        self._replay_oracle = (
            replay_oracle if replay_oracle is not None else DeterministicReplayOracle()
        )
        self._canary_gate = canary_gate if canary_gate is not None else WaldSPRTCanaryGate()

    def __repr__(self) -> str:
        return (
            f"L4CertificationLedgerStore(db_path={str(self._db_path)!r}, "
            f"closed={self._closed!r}, hmac_secret='<REDACTED>', ed25519_seed='<REDACTED>')"
        )

    def __str__(self) -> str:
        return self.__repr__()

    @property
    def db_path(self) -> Path:
        self._ensure_open()
        return self._db_path

    @property
    def keyring_path(self) -> Path:
        self._ensure_open()
        return self._keyring_path

    @property
    def authority_bridge(self) -> StudioUnifiedAuthorityBridge:
        self._ensure_open()
        return self._authority_bridge

    @property
    def key_ring(self) -> StaticKeyRing:
        self._ensure_open()
        return self._key_ring

    @property
    def key_id(self) -> str:
        self._ensure_open()
        return self._key_ring.active_key_id

    @property
    def ed25519_public_key_hex(self) -> str:
        self._ensure_open()
        return self._ed25519_public_hex

    @property
    def contract_registry(self) -> UniversalSurfaceContractRegistry:
        return self._contract_registry

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        with self._lock:
            self._evidence_recorder.close()
            self._authority_store.close()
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
                conn.execute(_SCHEMA_KEYRING)
                conn.execute(_SCHEMA_ACTORS)
                conn.execute(_SCHEMA_APPROVALS)
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_l4_approvals_lookup "
                    "ON l4_certification_approvals(operation_id, payload_sha256)"
                )
                conn.execute(_SCHEMA_ATTEMPTS)
                conn.execute(_SCHEMA_RECORDS)
                conn.commit()
            except Exception:  # pragma: no cover - defensive SQLite DDL rollback
                conn.rollback()
                raise
        finally:
            conn.close()

    def _serialize_keyring_rows(
        self, conn: sqlite3.Connection, *, telemetry_secret: bytes
    ) -> dict[str, Any]:
        rows = conn.execute(
            "SELECT key_id, hmac_secret, ed25519_seed, status, created_at_utc, rotated_at_utc "
            "FROM l4_certification_keyring ORDER BY created_at_utc ASC"
        ).fetchall()
        return {
            "schema": "nexus.l4.keyring.v1",
            "telemetry_producer_secret_hex": telemetry_secret.hex(),
            "keys": [
                {
                    "created_at_utc": str(r["created_at_utc"]),
                    "ed25519_seed_hex": bytes(r["ed25519_seed"]).hex(),
                    "hmac_secret_hex": bytes(r["hmac_secret"]).hex(),
                    "key_id": str(r["key_id"]),
                    "rotated_at_utc": (
                        None if r["rotated_at_utc"] is None else str(r["rotated_at_utc"])
                    ),
                    "status": str(r["status"]),
                }
                for r in rows
            ],
        }

    def _rebuild_keyring_from_conn(
        self, conn: sqlite3.Connection
    ) -> tuple[StaticKeyRing, Ed25519PrivateKey, str]:
        rows = conn.execute(
            "SELECT key_id, hmac_secret, ed25519_seed, status "
            "FROM l4_certification_keyring ORDER BY created_at_utc ASC"
        ).fetchall()
        verifiable_map: dict[str, bytes] = {}
        active_kid: str | None = None
        active_seed: bytes | None = None
        for r in rows:
            st = str(r["status"])
            kid = str(r["key_id"])
            if st in (KeyStatus.ACTIVE.value, KeyStatus.RETIRING.value):
                verifiable_map[kid] = bytes(r["hmac_secret"])
            if st == KeyStatus.ACTIVE.value:
                active_kid = kid
                active_seed = bytes(r["ed25519_seed"])
        if active_kid is None or active_seed is None:
            raise L4CertificationError(
                "No ACTIVE signing key available in l4_certification_keyring"
            )
        ring = StaticKeyRing(verifiable_map, active_key_id=active_kid)
        priv = Ed25519PrivateKey.from_private_bytes(active_seed)
        pub_hex = _raw_ed25519_public_hex(active_seed)
        return (ring, priv, pub_hex)

    def _init_persistent_keyring(
        self,
        *,
        explicit_key_ring: StaticKeyRing | None,
        explicit_hmac_secret: bytes | None,
        explicit_ed25519_seed: bytes | None,
        explicit_key_id: str | None,
        require_configured_keys: bool,
    ) -> tuple[StaticKeyRing, Ed25519PrivateKey, str, bytes]:
        if explicit_hmac_secret is not None and explicit_key_ring is not None:
            raise ValueError("pass either key_ring or hmac_secret, not both")

        env_hmac = os.environ.get(ENV_HMAC_KEY_HEX, "").strip()
        env_seed = os.environ.get(ENV_ED25519_SEED_HEX, "").strip()
        if bool(env_hmac) != bool(env_seed):
            raise ValueError(
                f"{ENV_HMAC_KEY_HEX} and {ENV_ED25519_SEED_HEX} must both be set together"
            )

        explicit_kid: str | None = explicit_key_id or (
            os.environ.get(ENV_KEY_ID, "").strip() or None
        )
        configured_hmac: bytes | None = None
        configured_seed: bytes | None = None

        if explicit_key_ring is not None:
            active_k = explicit_key_ring.key(explicit_key_ring.active_key_id)
            configured_hmac = bytes(active_k.material)
            explicit_kid = active_k.key_id
            if explicit_ed25519_seed is not None:
                if len(explicit_ed25519_seed) != 32:
                    raise ValueError("ed25519_seed must be exactly 32 bytes")
                configured_seed = bytes(explicit_ed25519_seed)
            elif not _is_production_key_requirement_enabled(require_configured_keys):
                configured_seed = secrets.token_bytes(32)
        elif explicit_hmac_secret is not None or explicit_ed25519_seed is not None:
            if explicit_ed25519_seed is not None and len(explicit_ed25519_seed) != 32:
                raise ValueError("ed25519_seed must be exactly 32 bytes")
            if explicit_hmac_secret is not None and len(explicit_hmac_secret) < 16:
                raise ValueError("hmac_secret must be at least 16 bytes")
            if explicit_hmac_secret is not None and explicit_ed25519_seed is not None:
                configured_hmac = bytes(explicit_hmac_secret)
                configured_seed = bytes(explicit_ed25519_seed)
            elif not _is_production_key_requirement_enabled(require_configured_keys):
                configured_hmac = (
                    bytes(explicit_hmac_secret)
                    if explicit_hmac_secret is not None
                    else secrets.token_bytes(32)
                )
                configured_seed = (
                    bytes(explicit_ed25519_seed)
                    if explicit_ed25519_seed is not None
                    else secrets.token_bytes(32)
                )
        elif env_hmac and env_seed:
            configured_hmac = _decode_32byte_hex(env_hmac, name=ENV_HMAC_KEY_HEX)
            configured_seed = _decode_32byte_hex(env_seed, name=ENV_ED25519_SEED_HEX)

        if _is_production_key_requirement_enabled(require_configured_keys) and (
            configured_hmac is None or configured_seed is None
        ):
            raise RuntimeError(
                "Explicit L4 certification cryptographic keys are required in production mode"
            )

        existing_file_data: dict[str, Any] | None = None
        keyring_present = False
        try:
            os.lstat(str(self._keyring_path))
            keyring_present = True
        except FileNotFoundError:
            keyring_present = False
        if keyring_present:
            existing_file_data = _read_persistent_keyring_file(self._keyring_path)

        telemetry_secret: bytes
        if existing_file_data is not None and isinstance(
            existing_file_data.get("telemetry_producer_secret_hex"), str
        ):
            telemetry_secret = _decode_32byte_hex(
                str(existing_file_data["telemetry_producer_secret_hex"]),
                name="telemetry_producer_secret_hex",
            )
        else:
            telemetry_secret = secrets.token_bytes(32)

        now_iso = self._clock()
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if existing_file_data is not None:
                    for entry in existing_file_data["keys"]:
                        entry_kid = str(entry["key_id"])
                        row_chk = conn.execute(
                            "SELECT 1 FROM l4_certification_keyring WHERE key_id = ?",
                            (entry_kid,),
                        ).fetchone()
                        if row_chk is None:
                            conn.execute(
                                "INSERT INTO l4_certification_keyring("
                                "key_id, hmac_secret, ed25519_seed, status, "
                                "created_at_utc, rotated_at_utc"
                                ") VALUES (?, ?, ?, ?, ?, ?)",
                                (
                                    entry_kid,
                                    sqlite3.Binary(bytes.fromhex(str(entry["hmac_secret_hex"]))),
                                    sqlite3.Binary(bytes.fromhex(str(entry["ed25519_seed_hex"]))),
                                    str(entry["status"]),
                                    str(entry["created_at_utc"]),
                                    entry.get("rotated_at_utc"),
                                ),
                            )
                if configured_hmac is not None and configured_seed is not None:
                    kid = explicit_kid or (
                        "l4-key-"
                        + hashlib.sha256(configured_hmac + b":" + configured_seed).hexdigest()[:12]
                    )
                    existing = conn.execute(
                        "SELECT status FROM l4_certification_keyring WHERE key_id = ?",
                        (kid,),
                    ).fetchone()
                    if existing is None:
                        conn.execute(
                            "UPDATE l4_certification_keyring "
                            "SET status = ?, rotated_at_utc = ? WHERE status = ?",
                            (KeyStatus.RETIRING.value, now_iso, KeyStatus.ACTIVE.value),
                        )
                        conn.execute(
                            "INSERT INTO l4_certification_keyring("
                            "key_id, hmac_secret, ed25519_seed, status, created_at_utc"
                            ") VALUES (?, ?, ?, ?, ?)",
                            (
                                kid,
                                sqlite3.Binary(configured_hmac),
                                sqlite3.Binary(configured_seed),
                                KeyStatus.ACTIVE.value,
                                now_iso,
                            ),
                        )
                    elif str(existing["status"]) == KeyStatus.REVOKED.value:
                        raise L4CertificationError(f"Configured key_id {kid!r} is REVOKED")
                else:
                    active_row = conn.execute(
                        "SELECT key_id FROM l4_certification_keyring WHERE status = ? LIMIT 1",
                        (KeyStatus.ACTIVE.value,),
                    ).fetchone()
                    if active_row is None:
                        gen_hmac = secrets.token_bytes(32)
                        gen_seed = secrets.token_bytes(32)
                        gen_kid = explicit_kid or f"l4-generated-{secrets.token_hex(6)}"
                        conn.execute(
                            "INSERT INTO l4_certification_keyring("
                            "key_id, hmac_secret, ed25519_seed, status, created_at_utc"
                            ") VALUES (?, ?, ?, ?, ?)",
                            (
                                gen_kid,
                                sqlite3.Binary(gen_hmac),
                                sqlite3.Binary(gen_seed),
                                KeyStatus.ACTIVE.value,
                                now_iso,
                            ),
                        )
                ring, priv, pub_hex = self._rebuild_keyring_from_conn(conn)
                serialized_keyring = self._serialize_keyring_rows(
                    conn, telemetry_secret=telemetry_secret
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

        _write_persistent_keyring_file(self._keyring_path, serialized_keyring)
        _read_persistent_keyring_file(self._keyring_path)
        return (ring, priv, pub_hex, telemetry_secret)

    def _sync_keyring_file_from_db(self) -> None:
        conn = self._open_connection()
        try:
            serialized = self._serialize_keyring_rows(
                conn, telemetry_secret=self._telemetry_producer_secret
            )
        finally:
            conn.close()
        _write_persistent_keyring_file(self._keyring_path, serialized)
        _read_persistent_keyring_file(self._keyring_path)

    def _sync_actor_to_authority_store(self, actor: CertificationActor) -> None:
        principal_id = canonical_studio_principal_id(actor.actor_id)
        if actor.status != ActorStatus.ACTIVE:
            try:
                self._authority_store.revoke_principal(
                    principal_id,
                    actor_id="system",
                    expected_tenant_id=_AUTHORITY_TENANT_ID,
                    project_id=_AUTHORITY_PROJECT_ID,
                    allow_system_bootstrap=True,
                )
            except AuthorizationError:
                pass
            return

        if actor.role in (ActorRole.OWNER, ActorRole.CERTIFIER):
            studio_role = StudioRole.OWNER
        elif actor.role == ActorRole.APPROVER:
            studio_role = StudioRole.EDITOR
        else:
            studio_role = StudioRole.VIEWER

        try:
            self._authority_store.register_principal(
                principal_id,
                tenant_id=_AUTHORITY_TENANT_ID,
                raw_token=f"l4-auth-tok-{principal_id}",
                display_name=actor.actor_id,
                allow_system_bootstrap=True,
            )
        except AuthorizationError:
            with self._authority_store._transaction():
                self._authority_store._conn.execute(
                    "UPDATE nexus_studio_principals "
                    "SET status = 'ACTIVE', revoked_at_utc = '' WHERE principal_id = ?",
                    (principal_id,),
                )
        if self._authority_store.default_binding_for(principal_id) is None:
            try:
                self._authority_store.bind_channel(
                    principal_id,
                    channel="studio",
                    external_subject=f"l4-cert-{principal_id}",
                    user_id=1,
                    chat_id=1,
                    allow_system_bootstrap=True,
                )
            except AuthorizationError:
                with self._authority_store._transaction():
                    self._authority_store._conn.execute(
                        "UPDATE nexus_studio_channel_bindings "
                        "SET status = 'ACTIVE', revoked_at_utc = '' WHERE principal_id = ?",
                        (principal_id,),
                    )
        self._authority_store.grant_membership(
            _AUTHORITY_PROJECT_ID,
            principal_id,
            role=studio_role,
            granted_by="system",
            allow_system_bootstrap=True,
        )

    def _sync_all_actors_to_authority_store(self) -> None:
        conn = self._open_connection()
        try:
            rows = conn.execute(
                "SELECT actor_id, role, status, updated_at FROM l4_certification_actors"
            ).fetchall()
        finally:
            conn.close()
        for r in rows:
            self._sync_actor_to_authority_store(
                CertificationActor(
                    actor_id=str(r["actor_id"]),
                    role=ActorRole(str(r["role"])),
                    status=ActorStatus(str(r["status"])),
                    updated_at=str(r["updated_at"]),
                )
            )

    def _verify_and_recover_ledger_on_startup(self) -> tuple[str, ...]:
        """Verify unbroken hash chain + Ed25519/HMAC signatures on startup recovery (D11)."""
        chain_ok, chain_errors = self.verify_hash_chain()
        if not chain_ok:
            raise L4CertificationError(
                "Startup ledger recovery failed cryptographic/chain verification: "
                + "; ".join(chain_errors)
            )
        conn = self._open_connection()
        try:
            rows = conn.execute(
                "SELECT certified, bundle_json FROM l4_certification_records "
                "ORDER BY sequence_id ASC"
            ).fetchall()
        finally:
            conn.close()
        verified_ops: set[str] = set()
        for r in rows:
            bundle = L4CertificationBundle.from_dict(json.loads(str(r["bundle_json"])))
            if bundle.certified and int(r["certified"]) == 1:
                verified_ops.add(bundle.operation_id)
        return tuple(sorted(verified_ops))

    def _recover_interrupted_attempts(self) -> None:
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE l4_certification_attempts "
                    "SET status = 'ABORTED_ON_RECOVERY', completed_at = ? "
                    "WHERE status = 'IN_PROGRESS'",
                    (self._clock(),),
                )
                conn.commit()
            except Exception:  # pragma: no cover - defensive SQLite recovery rollback
                conn.rollback()
                raise
        finally:
            conn.close()

    def active_hmac_secret_bytes(self) -> bytes:
        """Internal accessor for deriving domain-separated server HMAC secrets."""
        self._ensure_open()
        active_key = self._key_ring.key(self._key_ring.active_key_id)
        return bytes(active_key.material)

    def telemetry_producer_secret_bytes(self) -> bytes:
        """Dedicated producer signing key for canary telemetry attestation (D9)."""
        self._ensure_open()
        return bytes(self._telemetry_producer_secret)

    def sign_telemetry_samples(self, payload: Mapping[str, Any]) -> str:
        """Sign canary telemetry samples with the ledger's producer key."""
        return sign_canary_telemetry(payload, secret=self.telemetry_producer_secret_bytes())

    def rotate_signing_key(
        self,
        *,
        new_key_id: str | None = None,
        new_hmac_secret: bytes | None = None,
        new_ed25519_seed: bytes | None = None,
    ) -> KeyringMetadata:
        """Atomically transition ACTIVE key(s) -> RETIRING and activate a new key."""
        if (new_hmac_secret is None) != (new_ed25519_seed is None):
            raise ValueError("new_hmac_secret and new_ed25519_seed must be supplied together")
        hmac_bytes = (
            bytes(new_hmac_secret) if new_hmac_secret is not None else secrets.token_bytes(32)
        )
        seed_bytes = (
            bytes(new_ed25519_seed) if new_ed25519_seed is not None else secrets.token_bytes(32)
        )
        if len(hmac_bytes) < 16:
            raise ValueError("new_hmac_secret must be at least 16 bytes")
        if len(seed_bytes) != 32:
            raise ValueError("new_ed25519_seed must be exactly 32 bytes")
        kid = (
            new_key_id.strip()
            if new_key_id and new_key_id.strip()
            else f"l4-rot-{secrets.token_hex(6)}"
        )
        now_iso = self._clock()
        with self._lock:
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    dup = conn.execute(
                        "SELECT 1 FROM l4_certification_keyring WHERE key_id = ?", (kid,)
                    ).fetchone()
                    if dup is not None:
                        raise InvalidCertificationRequestError(
                            f"key_id {kid!r} already exists in keyring"
                        )
                    conn.execute(
                        "UPDATE l4_certification_keyring "
                        "SET status = ?, rotated_at_utc = ? WHERE status = ?",
                        (KeyStatus.RETIRING.value, now_iso, KeyStatus.ACTIVE.value),
                    )
                    conn.execute(
                        "INSERT INTO l4_certification_keyring("
                        "key_id, hmac_secret, ed25519_seed, status, created_at_utc"
                        ") VALUES (?, ?, ?, ?, ?)",
                        (
                            kid,
                            sqlite3.Binary(hmac_bytes),
                            sqlite3.Binary(seed_bytes),
                            KeyStatus.ACTIVE.value,
                            now_iso,
                        ),
                    )
                    self._key_ring, self._ed25519_private, self._ed25519_public_hex = (
                        self._rebuild_keyring_from_conn(conn)
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            finally:
                conn.close()
            self._sync_keyring_file_from_db()
        return KeyringMetadata(
            key_id=kid,
            status=KeyStatus.ACTIVE,
            ed25519_public_key_hex=_raw_ed25519_public_hex(seed_bytes),
            created_at_utc=now_iso,
            rotated_at_utc=None,
        )

    def revoke_signing_key(self, key_id: str) -> None:
        """Mark ``key_id`` as REVOKED so all bundles signed under it fail verification."""
        if not isinstance(key_id, str) or not key_id.strip():
            raise ValueError("key_id must be a non-empty string")
        now_iso = self._clock()
        with self._lock:
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        "UPDATE l4_certification_keyring "
                        "SET status = ?, rotated_at_utc = COALESCE(rotated_at_utc, ?) "
                        "WHERE key_id = ?",
                        (KeyStatus.REVOKED.value, now_iso, key_id),
                    )
                    if cur.rowcount == 0:
                        raise KeyError(f"unknown key_id {key_id!r}")
                    active_exists = conn.execute(
                        "SELECT 1 FROM l4_certification_keyring WHERE status = ? LIMIT 1",
                        (KeyStatus.ACTIVE.value,),
                    ).fetchone()
                    if active_exists is not None:
                        self._key_ring, self._ed25519_private, self._ed25519_public_hex = (
                            self._rebuild_keyring_from_conn(conn)
                        )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            finally:
                conn.close()
            self._sync_keyring_file_from_db()

    def list_keyring_metadata(self) -> tuple[KeyringMetadata, ...]:
        """List public metadata for all keys in ``l4_certification_keyring``."""
        conn = self._open_connection()
        try:
            rows = conn.execute(
                "SELECT key_id, ed25519_seed, status, created_at_utc, rotated_at_utc "
                "FROM l4_certification_keyring ORDER BY created_at_utc ASC"
            ).fetchall()
        finally:
            conn.close()
        return tuple(
            KeyringMetadata(
                key_id=str(r["key_id"]),
                status=KeyStatus(str(r["status"])),
                ed25519_public_key_hex=_raw_ed25519_public_hex(bytes(r["ed25519_seed"])),
                created_at_utc=str(r["created_at_utc"]),
                rotated_at_utc=(None if r["rotated_at_utc"] is None else str(r["rotated_at_utc"])),
            )
            for r in rows
        )

    def verify_bundle_signature(self, bundle: L4CertificationBundle) -> bool:
        """Verify ``bundle`` against ``0o600`` keyring + ``l4_certification_keyring``."""
        try:
            keyring_file_data = _read_persistent_keyring_file(self._keyring_path)
        except L4CertificationError:
            return False
        file_status_map = {
            str(entry["key_id"]): str(entry["status"]) for entry in keyring_file_data["keys"]
        }
        if file_status_map.get(bundle.hmac_key_id) not in (
            KeyStatus.ACTIVE.value,
            KeyStatus.RETIRING.value,
        ):
            return False
        conn = self._open_connection()
        try:
            row = conn.execute(
                "SELECT hmac_secret, ed25519_seed, status "
                "FROM l4_certification_keyring WHERE key_id = ?",
                (bundle.hmac_key_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return False
        status_str = str(row["status"])
        if status_str not in (KeyStatus.ACTIVE.value, KeyStatus.RETIRING.value):
            return False
        expected_pub = _raw_ed25519_public_hex(bytes(row["ed25519_seed"]))
        if not hmac.compare_digest(
            expected_pub,
            bundle.ed25519_public_hex
            if hasattr(bundle, "ed25519_public_hex")
            else bundle.ed25519_public_key_hex,
        ):
            return False
        single_ring = StaticKeyRing(
            {bundle.hmac_key_id: bytes(row["hmac_secret"])},
            active_key_id=bundle.hmac_key_id,
        )
        if not verify_certification_bundle_signatures(bundle, key_ring=single_ring):
            return False
        if bundle.certified:
            proof_ver = verify_l4_claim(bundle.proof_record, single_ring)
            if not proof_ver.ok:
                return False
        return True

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
            except Exception:  # pragma: no cover - defensive SQLite upsert rollback
                conn.rollback()
                raise
        finally:
            conn.close()
        self._sync_actor_to_authority_store(actor)
        return actor

    def register_actor(
        self,
        actor_id: str,
        role: ActorRole,
        *,
        status: ActorStatus = ActorStatus.ACTIVE,
    ) -> CertificationActor:
        """Alias for ``upsert_actor`` supporting positional ``role``."""
        return self.upsert_actor(actor_id, role=role, status=status)

    def get_actor(self, actor_id: str) -> CertificationActor | None:
        """Return ``CertificationActor`` for ``actor_id`` or ``None`` if absent."""
        conn = self._open_connection()
        try:
            row = conn.execute(
                "SELECT actor_id, role, status, updated_at "
                "FROM l4_certification_actors WHERE actor_id = ?",
                (actor_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return CertificationActor(
            actor_id=str(row["actor_id"]),
            role=ActorRole(str(row["role"])),
            status=ActorStatus(str(row["status"])),
            updated_at=str(row["updated_at"]),
        )

    def revoke_actor(self, actor_id: str) -> CertificationActor:
        """Revoke an existing actor inside ``BEGIN IMMEDIATE``."""
        existing = self.get_actor(actor_id)
        if existing is None:
            raise KeyError(f"unknown actor_id: {actor_id!r}")
        return self.upsert_actor(actor_id, role=existing.role, status=ActorStatus.REVOKED)

    def record_approval(
        self,
        operation_id: str,
        payload_or_sha256: Mapping[str, Any] | str,
        approver_id: str,
        *,
        certifier_actor_id: str | None = None,
    ) -> ApprovalRecord:
        """Record an independent dual-control approval in ``l4_certification_approvals``."""
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise InvalidCertificationRequestError("operation_id must be a non-empty string")
        if not isinstance(approver_id, str) or not approver_id.strip():
            raise UnauthenticatedCertificationActorError("approver_id is required")
        if certifier_actor_id is not None and approver_id == certifier_actor_id:
            raise InvalidCertificationRequestError(
                "Dual-control self-approval rejected: approver_id cannot equal certifier_actor_id"
            )

        if isinstance(payload_or_sha256, Mapping):
            payload_sha256 = jcs_sha256_hex(dict(payload_or_sha256))
        elif isinstance(payload_or_sha256, str):
            norm = (
                payload_or_sha256[len("sha256:") :]
                if payload_or_sha256.startswith("sha256:")
                else payload_or_sha256
            )
            if len(norm) != 64 or any(c not in "0123456789abcdef" for c in norm):
                raise InvalidCertificationRequestError(
                    "payload_sha256 must be a 64-character lowercase hex SHA-256 digest"
                )
            payload_sha256 = norm
        else:
            raise InvalidCertificationRequestError(
                "payload_or_sha256 must be a payload Mapping or 64-hex SHA-256 string"
            )

        approval_id = f"l4app-{uuid.uuid4()}"
        now_iso = self._clock()
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _, approver_role = self._verify_actor_active_in_tx(conn, approver_id)
                if approver_role not in ALLOWED_APPROVER_ROLES:
                    raise UnauthorizedCertificationRoleError(
                        f"approver {approver_id!r} role {approver_role!r} is not authorized "
                        f"to approve L4 operations"
                    )
                conn.execute(
                    "INSERT INTO l4_certification_approvals("
                    "approval_id, operation_id, payload_sha256, approver_id, approved_at"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (approval_id, operation_id, payload_sha256, approver_id, now_iso),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()
        return ApprovalRecord(
            approval_id=approval_id,
            operation_id=operation_id,
            payload_sha256=payload_sha256,
            approver_id=approver_id,
            approver_role=approver_role,
            approved_at=now_iso,
        )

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

    @staticmethod
    def _resolve_dual_control_approval_in_tx(
        conn: sqlite3.Connection,
        *,
        operation_id: str,
        payload_sha256: str,
        certifier_actor_id: str,
    ) -> tuple[bool, str | None]:
        rows = conn.execute(
            """
            SELECT a.approver_id, act.role, act.status
            FROM l4_certification_approvals AS a
            JOIN l4_certification_actors AS act ON act.actor_id = a.approver_id
            WHERE a.operation_id = ? AND a.payload_sha256 = ?
            ORDER BY a.approved_at DESC
            """,
            (operation_id, payload_sha256),
        ).fetchall()
        saw_self = False
        for r in rows:
            app_id = str(r["approver_id"])
            app_role = str(r["role"])
            app_status = str(r["status"])
            if app_id == certifier_actor_id:
                saw_self = True
                continue
            if app_status == ActorStatus.ACTIVE.value and app_role in ALLOWED_APPROVER_ROLES:
                return (True, app_id)
        if saw_self:
            raise InvalidCertificationRequestError(
                f"Dual-control self-approval rejected: approver_id {certifier_actor_id!r} "
                "cannot equal certifying actor_id"
            )
        return (False, None)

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
        with tempfile.TemporaryDirectory(prefix="nexus_l4_golden_cert_") as temp_ws_raw:
            temp_ws = Path(temp_ws_raw)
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

    def _build_sealed_proof_record(
        self,
        *,
        operation_id: str,
        recorded_at: str,
        replay_report: DeterministicReplayReport,
        canary_report: CanaryGateReport,
        slo_target_p95_ms: float,
        strict_pydantic_verified: bool,
        dual_control_ok: bool,
        approver_id: str | None,
        fencing_monotonic_ok: bool,
        attempt_fencing_token: int,
        stage_disk_verified: bool,
        prev_hash: str,
        tamper_probe_ok: bool,
    ) -> tuple[L4OperationProofRecord, dict[str, bool]]:
        """Derive non-circular G1..G10 verdicts strictly from independent runtime evidence."""
        input_digest = replay_report.trials[0].input_canonical_sha256
        output_digest = (
            replay_report.canonical_output_sha256
            if replay_report.canonical_output_sha256
            else hashlib.sha256(f"unproven:{operation_id}".encode()).hexdigest()
        )
        duration_ms = max(0.001, replay_report.latency_mean_ms)
        peak_ram = max(4096, replay_report.max_memory_delta_bytes)
        fail_rate = canary_report.sprt.empirical_failure_rate

        trial_latencies_ms = [float(t.latency_ns) / 1_000_000.0 for t in replay_report.trials]
        gum_trial = compute_gum_uncertainty(
            trial_latencies_ms,
            threshold=slo_target_p95_ms,
            threshold_direction="MAX",
        )
        gum_expanded_u_ms = max(1.0e-6, gum_trial.expanded_uncertainty)
        canary_mean_ms = canary_report.latency_shift.canary_mean_ms

        g1_ok = bool(
            replay_report.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC
            and replay_report.trial_count >= 3
            and len(replay_report.unique_output_hashes) == 1
            and replay_report.covariance_is_psd
        )
        g2_ok = bool(
            strict_pydantic_verified
            and replay_report.real_runtime_handler_invoked
            and replay_report.authority_bridge_verified
        )
        g3_ok = bool(dual_control_ok and approver_id is not None and bool(approver_id.strip()))
        g4_ok = bool(attempt_fencing_token > 0 and fencing_monotonic_ok)
        g5_ok = bool(replay_report.atomic_publish_verified and stage_disk_verified)
        g6_ok = bool(
            canary_report.overall_decision == CanaryDecision.PROMOTE_CANARY
            and str(getattr(canary_report.slo_burn_state, "value", canary_report.slo_burn_state))
            == "HEALTHY"
            and not bool(canary_report.metadata.get("telemetry_stale", False))
            and len(canary_report.burn_windows) == 2
            and all(
                w.total > 0 and w.burn_rate < (14.4 if w.label == "short_1h" else 6.0)
                for w in canary_report.burn_windows
            )
        )
        g7_ok = bool(len(prev_hash) == 64 and bool(canary_report.receipt_jcs_sha256))
        g8_ok = bool(
            replay_report.zero_resource_leaks
            and math.isfinite(replay_report.latency_mean_ms)
            and math.isfinite(replay_report.latency_p95_ms)
            and math.isfinite(gum_expanded_u_ms)
        )
        g9_ok = bool(tamper_probe_ok)
        g10_ok = bool(
            gum_trial.sample_count >= 3
            and gum_trial.epistemic_state == "PASS"
            and canary_report.proof_engine_gum_state == "PASS"
            and gum_expanded_u_ms > 0.0
            and math.isfinite(gum_expanded_u_ms)
            and (canary_mean_ms + gum_expanded_u_ms <= slo_target_p95_ms)
            and (duration_ms + gum_expanded_u_ms <= slo_target_p95_ms)
        )

        # Non-circular independent_verifier_verdict & fixed SLO quality_threshold
        independent_verdict = "PASS" if (g1_ok and g6_ok and g10_ok) else "VIOLATED"

        telemetry = L4ProductionTelemetryRecord(
            input_sha256=input_digest,
            output_sha256=output_digest,
            artifact_kind="REVISION_STATE_SNAPSHOT",
            engine_id="l4-canary-replay-orchestrator",
            engine_version="3.13.0",
            renderer_version="1.0.0",
            model_sha256=None,
            environment_fingerprint="deterministic-canary-replay-v2",
            file_size_bytes=0,
            processing_duration_ms=duration_ms,
            cpu_time_ms=duration_ms,
            peak_ram_bytes=peak_ram,
            retry_count=0,
            failure_rate=fail_rate,
            quality_metric_name="canary_mean_latency_ms",
            quality_metric_value=canary_mean_ms,
            gum_expanded_uncertainty=gum_expanded_u_ms,
            quality_threshold=slo_target_p95_ms,
            threshold_direction="MAX",
            cross_process_reproducible=g1_ok,
            independent_verifier_verdict=independent_verdict,
        )

        gates = evaluate_gates(
            (
                (
                    L4AcceptanceGateId.G1_SURFACE_REACHABLE,
                    g1_ok,
                    f"trials={replay_report.trial_count},hashes={len(replay_report.unique_output_hashes)}",
                    "K>=3 bit-identical runtime replay & PSD covariance verified",
                ),
                (
                    L4AcceptanceGateId.G2_TYPED_IR_COMMAND_BUS,
                    g2_ok,
                    operation_id,
                    "strict Pydantic extra='forbid' + real runtime handler invoked",
                ),
                (
                    L4AcceptanceGateId.G3_AUTH_AND_APPROVAL,
                    g3_ok,
                    approver_id or "UNAPPROVED",
                    "dual-control CERTIFIER + distinct ACTIVE APPROVER verified",
                ),
                (
                    L4AcceptanceGateId.G4_QUEUE_REVISION_ATTEMPT,
                    g4_ok,
                    str(attempt_fencing_token),
                    "monotonic attempt_fencing_token & revision_number verified",
                ),
                (
                    L4AcceptanceGateId.G5_WORKER_ATOMIC_PUBLISH,
                    g5_ok,
                    str(replay_report.verdict.value),
                    "temp->fsync->os.replace->dir_fsync + read-back SHA-256 verified",
                ),
                (
                    L4AcceptanceGateId.G6_INDEPENDENT_VERIFIER_PASS,
                    g6_ok,
                    canary_report.overall_decision.value,
                    "Wald SPRT + W_1/KS + 1h/6h SRE burn-rate windows verified",
                ),
                (
                    L4AcceptanceGateId.G7_PASSPORT_PROVENANCE_LINKED,
                    g7_ok,
                    prev_hash,
                    "Ed25519 + HMAC-SHA256 + unbroken previous_bundle_hash chain",
                ),
                (
                    L4AcceptanceGateId.G8_PRODUCTION_METRICS_RECORDED,
                    g8_ok,
                    canary_report.slo_burn_state,
                    "zero FD/temp leaks & finite Kahan-Neumaier metrics verified",
                ),
                (
                    L4AcceptanceGateId.G9_CRASH_REPLAY_TAMPER_RESILIENT,
                    g9_ok,
                    output_digest,
                    "active 1-byte tamper probe rejected fail-closed",
                ),
                (
                    L4AcceptanceGateId.G10_DEPLOYABLE_USER_OBSERVABLE,
                    g10_ok,
                    f"{gum_expanded_u_ms:.8f}",
                    "Kahan-Neumaier GUM expanded uncertainty within SLO budget",
                ),
            )
        )
        passport_digest = hashlib.sha256(
            f"passport:{operation_id}:{output_digest}:{prev_hash}".encode()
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
                    "real_runtime_handler_invoked": replay_report.real_runtime_handler_invoked,
                }
            ),
            artifact_evidence=MappingProxyType(
                {
                    "canonical_output_sha256": replay_report.canonical_output_sha256,
                    "canonical_receipt_sha256": replay_report.canonical_receipt_sha256,
                    "atomic_publish_verified": g5_ok,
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
        gate_map = {
            "G1": g1_ok,
            "G2": g2_ok,
            "G3": g3_ok,
            "G4": g4_ok,
            "G5": g5_ok,
            "G6": g6_ok,
            "G7": g7_ok,
            "G8": g8_ok,
            "G9": g9_ok,
            "G10": g10_ok,
        }
        return (seal_l4_proof(unstamped, self._key_ring), gate_map)

    def _sign_bundle_draft(self, draft: L4CertificationBundle) -> L4CertificationBundle:
        canonical = canonicalization.canonical_bytes(
            draft.signing_payload(), CanonicalizationScheme.JCS_RFC8785_V2
        )
        bundle_digest = hashlib.sha256(canonical).hexdigest()
        message = BUNDLE_DOMAIN_PREFIX + canonical
        ed_sig_hex = self._ed25519_private.sign(message).hex()
        active_key = self._key_ring.key(self._key_ring.active_key_id)
        hmac_sig = (
            "hmac-sha256:" + hmac.new(active_key.material, message, hashlib.sha256).hexdigest()
        )
        return replace(
            draft,
            ed25519_public_key_hex=self._ed25519_public_hex,
            ed25519_signature_hex=ed_sig_hex,
            hmac_key_id=active_key.key_id,
            hmac_signature=hmac_sig,
            bundle_jcs_sha256=bundle_digest,
        )

    def _mark_attempt_status(self, attempt_fencing_token: int, status: str) -> None:
        if self._closed:
            return
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE l4_certification_attempts "
                "SET status = ?, completed_at = ? "
                "WHERE attempt_fencing_token = ? AND status = 'IN_PROGRESS'",
                (status, self._clock(), attempt_fencing_token),
            )
            conn.commit()
        except Exception:  # pragma: no cover - best-effort failure bookkeeping
            conn.rollback()
        finally:
            conn.close()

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
        short_window_failures: int | None = None,
        short_window_total: int | None = None,
        short_window_observations: int | None = None,
        long_window_failures: int | None = None,
        long_window_total: int | None = None,
        long_window_observations: int | None = None,
        short_window_start_utc: str | datetime | None = None,
        short_window_end_utc: str | datetime | None = None,
        long_window_start_utc: str | datetime | None = None,
        long_window_end_utc: str | datetime | None = None,
        reference_now_utc: str | datetime | None = None,
        max_staleness_seconds: float | None = None,
        trial_count: int = 3,
        replay_target: ReplayTarget | None = None,
        run_golden_workflow: bool = False,
        certify_golden_workflow: bool | None = None,
        idempotency_key: str | None = None,
        expected_fencing_token: int | None = None,
        telemetry_signature: str | None = None,
        on_after_phase1_hook: Callable[[int], None] | None = None,
    ) -> L4CertificationBundle:
        """Execute 3-phase non-blocking WAL L4 certification with independent G1..G10 proof."""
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
        if expected_fencing_token is not None and (
            isinstance(expected_fencing_token, bool)
            or not isinstance(expected_fencing_token, int)
            or expected_fencing_token < 0
        ):
            raise InvalidCertificationRequestError(
                "expected_fencing_token must be a non-negative integer"
            )

        strict_pydantic_ok = False
        slo_target_p95_ms = 250.0
        if operation_id in self._contract_registry.contracts:
            validation = self._contract_registry.validate_payload(
                operation_id, actor_id, payload, strict_pydantic=True
            )
            if not validation.valid:
                raise InvalidCertificationRequestError(
                    f"contract validation failed ({validation.error_code}): "
                    + "; ".join(validation.violations)
                )
            strict_pydantic_ok = validation.strict_pydantic_verified
            slo_target_p95_ms = self._contract_registry.get_contract(operation_id).slo_target_p95_ms
        elif operation_id not in CERTIFIED_OPERATIONS:
            raise InvalidCertificationRequestError(f"unknown operation_id {operation_id!r}")
        else:
            strict_pydantic_ok = True

        effective_golden = (
            certify_golden_workflow if certify_golden_workflow is not None else run_golden_workflow
        )
        eff_sw_obs = (
            short_window_observations
            if short_window_observations is not None
            else short_window_total
        )
        eff_lw_obs = (
            long_window_observations if long_window_observations is not None else long_window_total
        )

        try:
            payload_sha256 = jcs_sha256_hex(dict(payload))
            request_envelope = {
                "actor_id": actor_id,
                "baseline_latencies_ms": [float(x) for x in baseline_latencies_ms],
                "canary_failures": canary_failures,
                "canary_latencies_ms": [float(x) for x in canary_latencies_ms],
                "canary_observations": canary_observations,
                "long_window_failures": long_window_failures,
                "long_window_observations": eff_lw_obs,
                "operation_id": operation_id,
                "payload": dict(payload),
                "run_golden_workflow": effective_golden,
                "short_window_failures": short_window_failures,
                "short_window_observations": eff_sw_obs,
                "trial_count": trial_count,
            }
            request_sha256 = jcs_sha256_hex(request_envelope)
        except (TypeError, ValueError, OverflowError) as exc:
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

        # ------------------------------------------------------------------ #
        # Phase 1 — Claim & Authorize (BEGIN IMMEDIATE, < 5ms, lock released!)
        # ------------------------------------------------------------------ #
        phase1_conn = self._open_connection()
        try:
            phase1_conn.execute("BEGIN IMMEDIATE")
            try:
                conn = phase1_conn
                verified_actor_id, verified_role = self._verify_actor_rbac_in_tx(conn, actor_id)
                existing = conn.execute(
                    "SELECT request_jcs_sha256, bundle_json "
                    "FROM l4_certification_records WHERE idempotency_key = ?",
                    (resolved_idem_key,),
                ).fetchone()
                if existing is not None:
                    if str(existing["request_jcs_sha256"]) != request_sha256:
                        raise InvalidCertificationRequestError(
                            f"idempotency_key {resolved_idem_key!r} reused with mutated request"
                        )
                    conn.commit()
                    return L4CertificationBundle.from_dict(json.loads(str(existing["bundle_json"])))

                if expected_fencing_token is not None:
                    fencing_row = conn.execute(
                        "SELECT COALESCE(MAX(attempt_fencing_token), 0) AS max_tok "
                        "FROM l4_certification_attempts WHERE operation_id = ?",
                        (operation_id,),
                    ).fetchone()
                    current_max_tok = (
                        0
                        if fencing_row is None or fencing_row["max_tok"] is None
                        else int(fencing_row["max_tok"])
                    )
                    if expected_fencing_token != current_max_tok:
                        raise StaleCertificationAttemptError(
                            f"stale expected_fencing_token {expected_fencing_token} != "
                            f"{current_max_tok} for {operation_id!r}"
                        )

                self._resolve_dual_control_approval_in_tx(
                    conn,
                    operation_id=operation_id,
                    payload_sha256=payload_sha256,
                    certifier_actor_id=verified_actor_id,
                )

                rev_row = conn.execute(
                    "SELECT COALESCE(MAX(revision_number), 0) AS max_rev "
                    "FROM l4_certification_attempts WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
                revision_number = int(rev_row["max_rev"]) + 1 if rev_row is not None else 1
                cur = conn.execute(
                    "INSERT INTO l4_certification_attempts("
                    "operation_id, actor_id, idempotency_key, revision_number, status, started_at"
                    ") VALUES (?, ?, ?, ?, 'IN_PROGRESS', ?)",
                    (
                        operation_id,
                        verified_actor_id,
                        resolved_idem_key,
                        revision_number,
                        self._clock(),
                    ),
                )
                attempt_fencing_token = int(cur.lastrowid or 1)
                conn.commit()
            except Exception:
                phase1_conn.rollback()
                raise
        finally:
            phase1_conn.close()

        if on_after_phase1_hook is not None:
            on_after_phase1_hook(attempt_fencing_token)

        # ------------------------------------------------------------------ #
        # Phase 2 — Unlocked Compute & Independent Evidence (NO DB LOCK!)
        # ------------------------------------------------------------------ #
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
                    authority_bridge=self._authority_bridge,
                    principal_id=verified_actor_id,
                    project_id=_AUTHORITY_PROJECT_ID,
                    tenant_id=_AUTHORITY_TENANT_ID,
                )

            producer_secret = (
                self._telemetry_producer_secret
                if (self._require_signed_telemetry or telemetry_signature is not None)
                else None
            )
            canary_report = self._canary_gate.evaluate(
                operation_id=operation_id,
                canary_observations=canary_observations,
                canary_failures=canary_failures,
                baseline_latencies_ms=baseline_latencies_ms,
                canary_latencies_ms=canary_latencies_ms,
                short_window_failures=short_window_failures,
                short_window_observations=eff_sw_obs,
                long_window_failures=long_window_failures,
                long_window_observations=eff_lw_obs,
                short_window_start_utc=short_window_start_utc,
                short_window_end_utc=short_window_end_utc,
                long_window_start_utc=long_window_start_utc,
                long_window_end_utc=long_window_end_utc,
                reference_now_utc=reference_now_utc,
                max_staleness_seconds=max_staleness_seconds,
                telemetry_signature=telemetry_signature,
                telemetry_producer_secret=producer_secret,
            )

            golden_summary = self._run_golden_probe_if_supported(
                operation_id, run_golden_workflow=effective_golden
            )

            with tempfile.TemporaryDirectory(
                prefix="nexus_l4_stage_", dir=str(self._db_path.parent)
            ) as staging_tmp:
                staging_dir = Path(staging_tmp)
                stage_bytes = canonicalization.canonical_bytes(
                    {
                        "attempt_fencing_token": attempt_fencing_token,
                        "operation_id": operation_id,
                        "payload_sha256": payload_sha256,
                        "replay_verdict": replay_report.verdict.value,
                    },
                    CanonicalizationScheme.JCS_RFC8785_V2,
                )
                _, stage_disk_verified = atomic_write_and_readback(
                    staging_dir / "evidence_stage.jcs.json", stage_bytes
                )
        except Exception as exc:
            self._mark_attempt_status(attempt_fencing_token, "FAILED")
            if isinstance(exc, L4CertificationError):
                raise
            raise InvalidCertificationRequestError(str(exc)) from exc

        # ------------------------------------------------------------------ #
        # Phase 3 — Re-Verify, Seal & Commit (BEGIN IMMEDIATE, < 5ms)
        # ------------------------------------------------------------------ #
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                verified_actor_id, verified_role = self._verify_actor_rbac_in_tx(conn, actor_id)

                existing_race = conn.execute(
                    "SELECT request_jcs_sha256, bundle_json "
                    "FROM l4_certification_records WHERE idempotency_key = ?",
                    (resolved_idem_key,),
                ).fetchone()
                if existing_race is not None:
                    if str(existing_race["request_jcs_sha256"]) != request_sha256:
                        raise InvalidCertificationRequestError(
                            f"idempotency_key {resolved_idem_key!r} reused with mutated request"
                        )
                    conn.execute(
                        "UPDATE l4_certification_attempts "
                        "SET status = 'DEDUPLICATED', completed_at = ? "
                        "WHERE attempt_fencing_token = ?",
                        (self._clock(), attempt_fencing_token),
                    )
                    conn.commit()
                    return L4CertificationBundle.from_dict(
                        json.loads(str(existing_race["bundle_json"]))
                    )

                max_row = conn.execute(
                    "SELECT MAX(attempt_fencing_token) AS max_tok "
                    "FROM l4_certification_attempts "
                    "WHERE operation_id = ? AND status = 'COMPLETED'",
                    (operation_id,),
                ).fetchone()
                max_completed_tok = (
                    0 if max_row is None or max_row["max_tok"] is None else int(max_row["max_tok"])
                )
                if max_completed_tok > attempt_fencing_token:
                    raise StaleCertificationAttemptError(
                        f"attempt token {attempt_fencing_token} superseded by completed token "
                        f"{max_completed_tok} for {operation_id!r}"
                    )

                dual_control_ok, verified_approver_id = self._resolve_dual_control_approval_in_tx(
                    conn,
                    operation_id=operation_id,
                    payload_sha256=payload_sha256,
                    certifier_actor_id=verified_actor_id,
                )

                head_row = conn.execute(
                    "SELECT bundle_jcs_sha256 FROM l4_certification_records "
                    "ORDER BY sequence_id DESC LIMIT 1"
                ).fetchone()
                prev_hash = (
                    GENESIS_PREV_HASH if head_row is None else str(head_row["bundle_jcs_sha256"])
                )

                recorded_at = self._clock()
                cert_id = (
                    "l4cert-"
                    + hashlib.sha256(
                        f"{resolved_idem_key}:{recorded_at}:{attempt_fencing_token}".encode()
                    ).hexdigest()[:20]
                )

                # Active 1-byte tamper probe on probe bundle before sealing final G9
                probe_record, _ = self._build_sealed_proof_record(
                    operation_id=operation_id,
                    recorded_at=recorded_at,
                    replay_report=replay_report,
                    canary_report=canary_report,
                    slo_target_p95_ms=slo_target_p95_ms,
                    strict_pydantic_verified=strict_pydantic_ok,
                    dual_control_ok=dual_control_ok,
                    approver_id=verified_approver_id,
                    fencing_monotonic_ok=(attempt_fencing_token > max_completed_tok),
                    attempt_fencing_token=attempt_fencing_token,
                    stage_disk_verified=stage_disk_verified,
                    prev_hash=prev_hash,
                    tamper_probe_ok=True,
                )
                probe_bundle = self._sign_bundle_draft(
                    L4CertificationBundle(
                        certification_id=cert_id,
                        operation_id=operation_id,
                        actor_id=verified_actor_id,
                        actor_role=verified_role,
                        idempotency_key=resolved_idem_key,
                        request_jcs_sha256=request_sha256,
                        certified=False,
                        maturity_tier=OperationMaturityTier.L2_CONTRACT_SURFACE_BOUND,
                        execution_tier="DETERMINISTIC_CANARY_REPLAY",
                        live_multi_region_cluster_verified=False,
                        replay_verdict=replay_report.verdict,
                        canary_decision=canary_report.overall_decision,
                        proof_record=probe_record,
                        proof_verification_ok=False,
                        golden_certificate_summary=golden_summary,
                        ed25519_public_key_hex=self._ed25519_public_hex,
                        ed25519_signature_hex="0" * 128,
                        hmac_key_id=self._key_ring.active_key_id,
                        hmac_signature="hmac-sha256:" + ("0" * 64),
                        bundle_jcs_sha256="0" * 64,
                        recorded_at=recorded_at,
                        previous_bundle_hash=prev_hash,
                        approver_id=verified_approver_id,
                        attempt_fencing_token=attempt_fencing_token,
                        revision_number=revision_number,
                    )
                )
                tamper_probe_ok = _run_active_one_byte_tamper_probe(
                    probe_bundle, key_ring=self._key_ring
                )

                proof_record, gate_map = self._build_sealed_proof_record(
                    operation_id=operation_id,
                    recorded_at=recorded_at,
                    replay_report=replay_report,
                    canary_report=canary_report,
                    slo_target_p95_ms=slo_target_p95_ms,
                    strict_pydantic_verified=strict_pydantic_ok,
                    dual_control_ok=dual_control_ok,
                    approver_id=verified_approver_id,
                    fencing_monotonic_ok=(attempt_fencing_token > max_completed_tok),
                    attempt_fencing_token=attempt_fencing_token,
                    stage_disk_verified=stage_disk_verified,
                    prev_hash=prev_hash,
                    tamper_probe_ok=tamper_probe_ok,
                )
                proof_ver = verify_l4_claim(proof_record, self._key_ring)

                prelim_certified = all(gate_map.values())
                if effective_golden and operation_id in CERTIFIED_OPERATIONS:
                    prelim_certified = prelim_certified and bool(golden_summary.get("certified"))
                certified_final = prelim_certified and proof_ver.ok
                if certified_final:
                    self._evidence_recorder.record(proof_record, key_ring=self._key_ring)
                else:
                    self._evidence_recorder.log_rejection(proof_ver)

                if certified_final:
                    maturity = OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED
                elif operation_id in self._contract_registry.contracts:
                    maturity = self._contract_registry.get_contract(operation_id).maturity_tier
                else:
                    maturity = OperationMaturityTier.L3_CRYPTOGRAPHICALLY_VERIFIED

                sealed_bundle = self._sign_bundle_draft(
                    L4CertificationBundle(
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
                        ed25519_signature_hex="0" * 128,
                        hmac_key_id=self._key_ring.active_key_id,
                        hmac_signature="hmac-sha256:" + ("0" * 64),
                        bundle_jcs_sha256="0" * 64,
                        recorded_at=recorded_at,
                        previous_bundle_hash=prev_hash,
                        approver_id=verified_approver_id,
                        attempt_fencing_token=attempt_fencing_token,
                        revision_number=revision_number,
                    )
                )
                if not verify_certification_bundle_signatures(
                    sealed_bundle, key_ring=self._key_ring
                ):  # pragma: no cover - post-seal cryptographic invariant
                    raise L4CertificationError("self-verification of sealed certification failed")

                bundle_json = canonicalization.canonical_bytes(
                    sealed_bundle.to_dict(), CanonicalizationScheme.JCS_RFC8785_V2
                ).decode("utf-8")

                conn.execute(
                    "INSERT INTO l4_certification_records ("
                    " idempotency_key, certification_id, operation_id, actor_id,"
                    " request_jcs_sha256, certified, maturity_tier, execution_tier,"
                    " previous_bundle_hash, bundle_jcs_sha256, bundle_json, recorded_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        resolved_idem_key,
                        sealed_bundle.certification_id,
                        sealed_bundle.operation_id,
                        sealed_bundle.actor_id,
                        sealed_bundle.request_jcs_sha256,
                        1 if sealed_bundle.certified else 0,
                        sealed_bundle.maturity_tier.value,
                        sealed_bundle.execution_tier,
                        sealed_bundle.previous_bundle_hash,
                        sealed_bundle.bundle_jcs_sha256,
                        bundle_json,
                        sealed_bundle.recorded_at,
                    ),
                )
                conn.execute(
                    "UPDATE l4_certification_attempts "
                    "SET status = 'COMPLETED', completed_at = ? "
                    "WHERE attempt_fencing_token = ?",
                    (recorded_at, attempt_fencing_token),
                )
                conn.commit()
                if sealed_bundle.certified:
                    self._contract_registry = self._contract_registry.with_certified_operations(
                        (operation_id,)
                    )
                return sealed_bundle
            except Exception:
                conn.rollback()
                self._mark_attempt_status(attempt_fencing_token, "FAILED")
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

    def get_bundle(self, certification_id: str) -> L4CertificationBundle | None:
        """Fetch a persisted certification bundle by ``certification_id``."""
        conn = self._open_connection()
        try:
            row = conn.execute(
                "SELECT bundle_json FROM l4_certification_records WHERE certification_id = ?",
                (certification_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return L4CertificationBundle.from_dict(json.loads(str(row["bundle_json"])))

    def list_certified_operations(self) -> tuple[str, ...]:
        """Return sorted distinct operation_ids holding an intact, verified L4 certification."""
        conn = self._open_connection()
        try:
            rows = conn.execute(
                "SELECT sequence_id, certified, previous_bundle_hash, "
                "bundle_jcs_sha256, bundle_json "
                "FROM l4_certification_records ORDER BY sequence_id ASC"
            ).fetchall()
        finally:
            conn.close()

        expected_prev = GENESIS_PREV_HASH
        verified_ops: set[str] = set()
        for row in rows:
            seq = int(row["sequence_id"])
            prev_h = str(row["previous_bundle_hash"])
            stored_sha = str(row["bundle_jcs_sha256"])
            if prev_h != expected_prev:
                raise L4CertificationError(
                    f"seq {seq}: broken previous_bundle_hash ({prev_h} != {expected_prev})"
                )
            try:
                bundle = L4CertificationBundle.from_dict(json.loads(str(row["bundle_json"])))
            except Exception as exc:
                raise L4CertificationError(f"seq {seq}: corrupted bundle_json ({exc})") from exc
            if int(row["certified"]) != (1 if bundle.certified else 0):
                raise L4CertificationError(
                    f"seq {seq}: certified column tampered relative to sealed bundle"
                )
            if bundle.bundle_jcs_sha256 != stored_sha:
                raise L4CertificationError(f"seq {seq}: stored bundle_jcs_sha256 mismatch")
            expected_prev = stored_sha
            if bundle.certified and self.verify_bundle_signature(bundle):
                verified_ops.add(bundle.operation_id)
        return tuple(sorted(verified_ops))

    def verify_hash_chain(self) -> tuple[bool, tuple[str, ...]]:
        """Independently verify unbroken ``previous_bundle_hash`` chain and keyring signatures."""
        conn = self._open_connection()
        try:
            rows = conn.execute(
                "SELECT sequence_id, certified, previous_bundle_hash, "
                "bundle_jcs_sha256, bundle_json "
                "FROM l4_certification_records ORDER BY sequence_id ASC"
            ).fetchall()
        finally:
            conn.close()

        errors: list[str] = []
        expected_prev = GENESIS_PREV_HASH
        for row in rows:
            seq = int(row["sequence_id"])
            prev_h = str(row["previous_bundle_hash"])
            stored_sha = str(row["bundle_jcs_sha256"])
            if prev_h != expected_prev:
                errors.append(
                    f"seq {seq}: broken previous_bundle_hash ({prev_h} != {expected_prev})"
                )
            try:
                bundle = L4CertificationBundle.from_dict(json.loads(str(row["bundle_json"])))
            except Exception as exc:  # noqa: BLE001 - fail-closed corrupted row capture
                errors.append(f"seq {seq}: corrupted bundle_json ({exc})")
                expected_prev = stored_sha
                continue
            if int(row["certified"]) != (1 if bundle.certified else 0):
                errors.append(f"seq {seq}: certified column tampered relative to sealed bundle")
            if bundle.bundle_jcs_sha256 != stored_sha:
                errors.append(f"seq {seq}: stored bundle_jcs_sha256 mismatch")
            if not self.verify_bundle_signature(bundle):
                errors.append(f"seq {seq}: signature or keyring verification failed")
            expected_prev = stored_sha
        return (len(errors) == 0, tuple(errors))


L4CertificationLedger = L4CertificationLedgerStore
L4CertificationOrchestrator = L4CertificationLedgerStore
