"""Multi-host lease fencing, consistent snapshots and remote CAS disaster recovery.

Wave 7 production package. Every module here is self-contained (stdlib +
``cryptography``/``connect.key_provider`` only) so the Studio API router can
import it lazily from inside a route function without widening the import
closure of ``api/app.py``.

* :mod:`fenced_lease_consensus` — Kleppmann monotonic fencing tokens, Lamport
  causal ordering, clock-skew anomaly flags and deterministic stale-lease
  takeover on a SQLite WAL ledger.
* :mod:`chandy_lamport_snapshot` — consistent-cut snapshotting across the
  relational WAL state, the execution outbox and the CAS blob inventory.
* :mod:`remote_cas_dr_verifier` — authenticated AEAD chunk replication into a
  remote object store, RFC 6962 Merkle audit proofs and clean-room restore
  drills with an explicit ``dr_environment_class`` honesty label.

The package is a lazy facade (PEP 562): both the module names and every public
symbol resolve on first attribute access.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .chandy_lamport_snapshot import (
        CasBlob,
        CausalEvent,
        ConsistentCutSnapshot,
        CutVerificationReport,
        EventType,
        InconsistentCutError,
        OutboxMessage,
        OutboxState,
        SnapshotError,
        SnapshotLedger,
        SnapshotLedgerClosedError,
        canonical_snapshot_bytes,
    )
    from .fenced_lease_consensus import (
        ABA_SPLIT_BRAIN_PREVENTED,
        ClockSkewAnomaly,
        ClosedLedgerError,
        FenceCommitReceipt,
        FencedLeaseLedger,
        FenceRejectReason,
        FencingError,
        LeaseDisposition,
        LeaseGrant,
        LeaseHeldError,
        LeaseSealMismatchError,
        LeaseStillHeldError,
        StaleFencingTokenError,
        UnknownFencingTokenError,
        canonical_seal_bytes,
    )
    from .remote_cas_dr_verifier import (
        CHUNK_HEADER_MAGIC,
        CLEAN_ROOM,
        LIVE_CLOUD,
        NONCE_BYTES,
        BundleFileEntry,
        DisasterRecoveryManifest,
        DRDrillVerificationReport,
        DrEnvironmentClass,
        DrFault,
        DrFaultKind,
        DrKeyProvider,
        DrKeyringError,
        DRManifestSigner,
        DrReplicationError,
        Ed25519ManifestSigner,
        Ed25519ManifestVerifier,
        EncryptedChunkRecord,
        HmacManifestSigner,
        KeyMaterial,
        LocalObjectStoreEmulator,
        ManifestSignatureError,
        MerkleAuditTree,
        RemoteCasReplicator,
        RemoteObjectStoreTransportProtocol,
        RestoreTargetError,
        SignedDisasterRecoveryManifest,
        StoredObject,
        TamperOrTruncationError,
        bundle_stream,
        execute_clean_room_restore_drill,
        leaf_hash,
        node_hash,
    )

_MODULES: Final[tuple[str, ...]] = (
    "fenced_lease_consensus",
    "chandy_lamport_snapshot",
    "remote_cas_dr_verifier",
)

__all__: Final[tuple[str, ...]] = (
    *_MODULES,
    "ABA_SPLIT_BRAIN_PREVENTED",
    "BundleFileEntry",
    "CasBlob",
    "CausalEvent",
    "CHUNK_HEADER_MAGIC",
    "CLEAN_ROOM",
    "ClockSkewAnomaly",
    "ClosedLedgerError",
    "ConsistentCutSnapshot",
    "CutVerificationReport",
    "DRDrillVerificationReport",
    "DRManifestSigner",
    "DisasterRecoveryManifest",
    "DrEnvironmentClass",
    "DrFault",
    "DrFaultKind",
    "DrKeyProvider",
    "DrKeyringError",
    "DrReplicationError",
    "Ed25519ManifestSigner",
    "Ed25519ManifestVerifier",
    "EncryptedChunkRecord",
    "EventType",
    "FenceCommitReceipt",
    "FenceRejectReason",
    "FencedLeaseLedger",
    "FencingError",
    "HmacManifestSigner",
    "InconsistentCutError",
    "KeyMaterial",
    "LIVE_CLOUD",
    "LeaseDisposition",
    "LeaseGrant",
    "LeaseHeldError",
    "LeaseSealMismatchError",
    "LeaseStillHeldError",
    "LocalObjectStoreEmulator",
    "ManifestSignatureError",
    "MerkleAuditTree",
    "NONCE_BYTES",
    "OutboxMessage",
    "OutboxState",
    "RemoteCasReplicator",
    "RemoteObjectStoreTransportProtocol",
    "RestoreTargetError",
    "SignedDisasterRecoveryManifest",
    "SnapshotError",
    "SnapshotLedger",
    "SnapshotLedgerClosedError",
    "StaleFencingTokenError",
    "StoredObject",
    "TamperOrTruncationError",
    "UnknownFencingTokenError",
    "bundle_stream",
    "canonical_seal_bytes",
    "canonical_snapshot_bytes",
    "execute_clean_room_restore_drill",
    "leaf_hash",
    "node_hash",
)


def __getattr__(name: str) -> object:
    """Lazily import the submodule (or the symbol it owns) on first access."""
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    if name in _MODULES:
        return importlib.import_module(f"{__name__}.{name}")
    for module_name in _MODULES:
        module = importlib.import_module(f"{__name__}.{module_name}")
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
