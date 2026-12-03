"""Authenticated remote CAS replication and clean-room restore verification.

Wave 7 closes the disaster-recovery limitation of PR #356 / PR #371: a backup
is only *verifiable* if every byte of it can be re-derived and re-checked
end-to-end in an isolated environment. This module provides:

* :class:`RemoteObjectStoreTransportProtocol` — the smallest S3/R2/B2-shaped
  transport contract (put/get/list/delete, multipart ETag, content-MD5) and
  :class:`LocalObjectStoreEmulator`, a real cryptographic in-process object
  store that computes multipart ETags exactly like S3 and can inject
  deterministic network faults (truncation, bit flip, dropped object).
* :class:`RemoteCasReplicator` — deterministic bundling of a snapshot
  directory, chunked **AES-256-GCM** encryption (per-chunk HKDF-derived
  256-bit keys from the active KEK of a rotating key ring, unique 96-bit
  nonces, canonical AAD), an **RFC 6962** Merkle audit tree
  (``0x00`` leaf / ``0x01`` internal prefixes) over the encrypted chunks and
  a signed :class:`DisasterRecoveryManifest` (HMAC-SHA256 or Ed25519).
* :func:`execute_clean_room_restore_drill` — restores into a fresh isolated
  directory, verifies signature, every chunk's AEAD tag and Merkle inclusion
  proof, every file's SHA-256, the relational foreign-key integrity of any
  restored SQLite database and the provenance DAG, measures ``rto_ms`` and
  ``rpo_events``, and fails closed with :class:`TamperOrTruncationError` when
  a single bit of ciphertext, nonce or manifest was mutated.

Epistemic honesty (Invariant 8): every manifest and report carries
``dr_environment_class`` — ``CLEAN_ROOM_AEAD_CAS_VERIFIED`` for an emulated
transport (offline CI) and ``LIVE_CLOUD_PROVIDER_VERIFIED`` only when the
transport itself declares live cloud credentials. A simulated drill can never
be mistaken for a live multi-region restore.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import stat
import struct
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

__all__ = [
    "CHUNK_HEADER_MAGIC",
    "DRManifestSigner",
    "Ed25519ManifestSigner",
    "Ed25519ManifestVerifier",
    "BundleFileEntry",
    "DisasterRecoveryManifest",
    "DRDrillVerificationReport",
    "DrEnvironmentClass",
    "DrFault",
    "DrFaultKind",
    "DrKeyProvider",
    "DrKeyringError",
    "DrReplicationError",
    "EncryptedChunkRecord",
    "HmacManifestSigner",
    "KeyMaterial",
    "LocalObjectStoreEmulator",
    "ManifestSignatureError",
    "MerkleAuditTree",
    "RemoteCasReplicator",
    "RemoteObjectStoreTransportProtocol",
    "RestoreTargetError",
    "SignedDisasterRecoveryManifest",
    "StoredObject",
    "TamperOrTruncationError",
    "bundle_stream",
    "execute_clean_room_restore_drill",
    "leaf_hash",
    "node_hash",
]

DrEnvironmentClass = Literal[
    "CLEAN_ROOM_AEAD_CAS_VERIFIED",
    "LIVE_CLOUD_PROVIDER_VERIFIED",
]
CLEAN_ROOM: Final[DrEnvironmentClass] = "CLEAN_ROOM_AEAD_CAS_VERIFIED"
LIVE_CLOUD: Final[DrEnvironmentClass] = "LIVE_CLOUD_PROVIDER_VERIFIED"

CHUNK_HEADER_MAGIC: Final[bytes] = b"NEXUSDR1"
NONCE_BYTES: Final[int] = 12
KEY_BYTES: Final[int] = 32
DEFAULT_CHUNK_SIZE: Final[int] = 1 << 20
_HEX64: Final[int] = 64


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class DrReplicationError(RuntimeError):
    """Base class for DR replication/restore refusals."""


class DrKeyringError(DrReplicationError):
    """The key ring cannot satisfy a key request."""


class TamperOrTruncationError(DrReplicationError):
    """A ciphertext, nonce, proof or manifest byte failed verification."""


class ManifestSignatureError(DrReplicationError):
    """The manifest signature does not verify."""


class RestoreTargetError(DrReplicationError):
    """The restore target is not a fresh, isolated directory."""


# --------------------------------------------------------------------------- #
# Key material (structural typing: ``connect.key_provider.StaticKeyRing`` fits)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class KeyMaterial:
    key_id: str
    material: bytes

    def __post_init__(self) -> None:
        if not self.key_id or not self.key_id.isascii():
            raise DrKeyringError("key_id must be a non-empty ASCII identifier")
        if len(self.material) != KEY_BYTES:
            raise DrKeyringError(f"AEAD keys must be exactly {KEY_BYTES * 8} bits")

    def __repr__(self) -> str:
        return f"KeyMaterial(key_id={self.key_id!r}, material=<redacted>)"

    def __str__(self) -> str:
        return repr(self)


class DrKeyProvider(Protocol):
    """Rotation-capable key provider (``StaticKeyRing`` satisfies it)."""

    @property
    def active_key_id(self) -> str: ...

    def key(self, key_id: str) -> Any: ...


def _resolve_key(provider: DrKeyProvider, key_id: str) -> KeyMaterial:
    try:
        material = provider.key(key_id)
    except Exception as exc:  # KeyProviderError or any typed refusal
        raise DrKeyringError(f"key {key_id!r} is not available in the key ring") from exc
    return KeyMaterial(key_id=str(material.key_id), material=bytes(material.material))


# --------------------------------------------------------------------------- #
# RFC 6962 Merkle audit tree
# --------------------------------------------------------------------------- #


def leaf_hash(leaf: bytes) -> bytes:
    """``HASH(0x00 || leaf)``."""
    return hashlib.sha256(b"\x00" + leaf).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    """``HASH(0x01 || left || right)``."""
    return hashlib.sha256(b"\x01" + left + right).digest()


def _largest_power_of_two_smaller(n: int) -> int:
    k = 1
    while k * 2 < n:
        k *= 2
    return k


class MerkleAuditTree:
    """RFC 6962 §2.1 Merkle audit tree with inclusion-proof generation."""

    def __init__(self, leaves: Sequence[bytes]) -> None:
        self._leaves: tuple[bytes, ...] = tuple(bytes(leaf) for leaf in leaves)
        self._roots: dict[tuple[int, int], bytes] = {}
        self._root = self._mth(0, len(self._leaves))

    @property
    def leaves(self) -> tuple[bytes, ...]:
        return self._leaves

    @property
    def tree_size(self) -> int:
        return len(self._leaves)

    @property
    def root(self) -> bytes:
        return self._root

    def root_hex(self) -> str:
        return self._root.hex()

    def _mth(self, start: int, end: int) -> bytes:
        cached = self._roots.get((start, end))
        if cached is not None:
            return cached
        n = end - start
        if n == 0:
            root = hashlib.sha256(b"").digest()
        elif n == 1:
            root = leaf_hash(self._leaves[start])
        else:
            k = _largest_power_of_two_smaller(n)
            root = node_hash(self._mth(start, start + k), self._mth(start + k, end))
        self._roots[(start, end)] = root
        return root

    def inclusion_proof(self, index: int) -> tuple[bytes, ...]:
        """``PATH(m, D[n])`` — the sibling hashes from leaf ``index`` to the root."""
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("index must be an int")
        n = len(self._leaves)
        if index < 0 or index >= n:
            raise IndexError(f"leaf index {index} outside tree of size {n}")
        # Siblings are discovered top-down; RFC 6962 PATH() lists them bottom-up.
        siblings: list[bytes] = []
        start, end, m = 0, n, index
        while end - start > 1:
            k = _largest_power_of_two_smaller(end - start)
            if m < k:
                siblings.append(self._mth(start + k, end))
                end = start + k
            else:
                siblings.append(self._mth(start, start + k))
                start = start + k
                m -= k
        return tuple(reversed(siblings))

    @staticmethod
    def verify_inclusion_proof(
        *,
        leaf: bytes,
        index: int,
        tree_size: int,
        proof: Sequence[bytes],
        root: bytes,
    ) -> bool:
        """RFC 6962 §2.1.3.2 verification; fails closed on any inconsistency."""
        if tree_size <= 0 or index < 0 or index >= tree_size:
            return False
        fn, sn = index, tree_size - 1
        computed = leaf_hash(bytes(leaf))
        for sibling in proof:
            if sn == 0:
                return False
            if fn % 2 == 1 or fn == sn:
                computed = node_hash(bytes(sibling), computed)
                if fn % 2 == 0:
                    while fn % 2 == 0 and fn != 0:
                        fn >>= 1
                        sn >>= 1
            else:
                computed = node_hash(computed, bytes(sibling))
            fn >>= 1
            sn >>= 1
        return sn == 0 and hmac.compare_digest(computed, bytes(root))


# --------------------------------------------------------------------------- #
# Remote object store: protocol + local cryptographic emulator
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class StoredObject:
    bucket: str
    key: str
    size_bytes: int
    sha256_hex: str
    etag: str
    content_md5_b64: str
    multipart: bool
    part_count: int


class RemoteObjectStoreTransportProtocol(Protocol):
    """S3/R2/B2-shaped object transport. Implementations declare their class."""

    environment_class: DrEnvironmentClass

    def put_object(self, bucket: str, key: str, data: bytes) -> StoredObject: ...

    def get_object(self, bucket: str, key: str) -> bytes: ...

    def object_exists(self, bucket: str, key: str) -> bool: ...

    def list_objects(self, bucket: str, prefix: str) -> tuple[str, ...]: ...

    def delete_object(self, bucket: str, key: str) -> None: ...


class DrFaultKind(str, Enum):
    TRUNCATE = "TRUNCATE"
    BIT_FLIP = "BIT_FLIP"
    DROP = "DROP"
    NETWORK_ERROR = "NETWORK_ERROR"


@dataclass(frozen=True)
class DrFault:
    """One deterministic fault: fires once for the first matching ``get_object``."""

    kind: DrFaultKind
    key_contains: str = ""


def s3_multipart_etag(data: bytes, *, part_size: int) -> tuple[str, int]:
    """S3-style ETag: ``md5(concat(md5(part_i)))-N`` (single part: plain md5)."""
    if part_size <= 0:
        raise ValueError("part_size must be positive")
    if len(data) <= part_size:
        return hashlib.md5(data).hexdigest(), 1  # noqa: S324 - ETag is not security
    parts = [data[i : i + part_size] for i in range(0, len(data), part_size)]
    digest = hashlib.md5(b"".join(hashlib.md5(p).digest() for p in parts))  # noqa: S324
    return f"{digest.hexdigest()}-{len(parts)}", len(parts)


class LocalObjectStoreEmulator:
    """In-process object store with real digests, multipart ETags and faults.

    It is deliberately *not* a mock of a cloud SDK: every object is stored
    with its SHA-256, content-MD5 and S3 multipart ETag, and reads can be
    corrupted deterministically to prove the verifier fails closed. Its
    ``environment_class`` is always ``CLEAN_ROOM_AEAD_CAS_VERIFIED``.
    """

    environment_class: DrEnvironmentClass = CLEAN_ROOM

    def __init__(self, *, part_size: int = 5 * 1024 * 1024) -> None:
        if part_size <= 0:
            raise ValueError("part_size must be positive")
        self._part_size = part_size
        self._objects: dict[tuple[str, str], bytes] = {}
        self._faults: list[DrFault] = []
        self.put_count = 0
        self.get_count = 0

    # -- fault injection -----------------------------------------------------

    def inject_fault(self, fault: DrFault) -> None:
        self._faults.append(fault)

    def pending_faults(self) -> tuple[DrFault, ...]:
        return tuple(self._faults)

    def _take_fault(self, key: str) -> DrFault | None:
        for index, fault in enumerate(self._faults):
            if fault.key_contains in key:
                del self._faults[index]
                return fault
        return None

    # -- transport surface ---------------------------------------------------

    def put_object(self, bucket: str, key: str, data: bytes) -> StoredObject:
        if not bucket or not key:
            raise ValueError("bucket and key are required")
        payload = bytes(data)
        self._objects[(bucket, key)] = payload
        self.put_count += 1
        etag, parts = s3_multipart_etag(payload, part_size=self._part_size)
        return StoredObject(
            bucket=bucket,
            key=key,
            size_bytes=len(payload),
            sha256_hex=hashlib.sha256(payload).hexdigest(),
            etag=etag,
            content_md5_b64=base64.b64encode(hashlib.md5(payload).digest()).decode("ascii"),  # noqa: S324
            multipart=parts > 1,
            part_count=parts,
        )

    def get_object(self, bucket: str, key: str) -> bytes:
        self.get_count += 1
        fault = self._take_fault(key)
        if fault is not None and fault.kind is DrFaultKind.NETWORK_ERROR:
            raise ConnectionError(f"simulated network error while fetching {key!r}")
        try:
            payload = self._objects[(bucket, key)]
        except KeyError as exc:
            raise KeyError(f"no such object: {bucket}/{key}") from exc
        if fault is None:
            return payload
        if fault.kind is DrFaultKind.DROP:
            del self._objects[(bucket, key)]
            raise KeyError(f"object dropped: {bucket}/{key}")
        if fault.kind is DrFaultKind.TRUNCATE:
            return payload[:-1] if payload else payload
        if fault.kind is DrFaultKind.BIT_FLIP:
            if not payload:
                return payload
            flipped = bytearray(payload)
            flipped[-1] ^= 0x01
            return bytes(flipped)
        raise AssertionError("unreachable fault kind")  # pragma: no cover

    def object_exists(self, bucket: str, key: str) -> bool:
        return (bucket, key) in self._objects

    def list_objects(self, bucket: str, prefix: str) -> tuple[str, ...]:
        return tuple(sorted(k for (b, k) in self._objects if b == bucket and k.startswith(prefix)))

    def delete_object(self, bucket: str, key: str) -> None:
        self._objects.pop((bucket, key), None)

    # -- test/diagnostic surface (not part of the protocol) -------------------

    def mutate_object(self, bucket: str, key: str, mutator: Callable[[bytes], bytes]) -> None:
        """Directly rewrite a stored object (models a bit-rot on the remote)."""
        self._objects[(bucket, key)] = mutator(self._objects[(bucket, key)])

    def stored_keys(self) -> tuple[str, ...]:
        return tuple(sorted(f"{b}/{k}" for (b, k) in self._objects))


# --------------------------------------------------------------------------- #
# Manifest + signature
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class EncryptedChunkRecord:
    index: int
    object_key: str
    nonce_hex: str
    key_id: str
    plaintext_sha256: str
    plaintext_size: int
    ciphertext_sha256: str
    ciphertext_size: int
    leaf_hash_hex: str = ""

    def canonical_bytes(self) -> bytes:
        return json.dumps(
            {
                "index": self.index,
                "object_key": self.object_key,
                "nonce_hex": self.nonce_hex,
                "key_id": self.key_id,
                "plaintext_sha256": self.plaintext_sha256,
                "plaintext_size": self.plaintext_size,
                "ciphertext_sha256": self.ciphertext_sha256,
                "ciphertext_size": self.ciphertext_size,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")

    def with_leaf(self) -> EncryptedChunkRecord:
        return EncryptedChunkRecord(
            **{**self.__dict__, "leaf_hash_hex": leaf_hash(self.canonical_bytes()).hex()}
        )


@dataclass(frozen=True)
class BundleFileEntry:
    relative_path: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class DisasterRecoveryManifest:
    manifest_version: int
    backup_id: str
    created_at_ns: int
    bucket: str
    source_label: str
    snapshot_sha256: str
    source_event_count: int
    chunk_size: int
    total_plaintext_bytes: int
    aead: str
    kdf: str
    active_key_id: str
    merkle_root_hex: str
    dr_environment_class: DrEnvironmentClass
    transport_class: str
    files: tuple[BundleFileEntry, ...]
    chunks: tuple[EncryptedChunkRecord, ...]

    @property
    def chunk_count(self) -> int:
        return len(self.chunks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_version": self.manifest_version,
            "backup_id": self.backup_id,
            "created_at_ns": self.created_at_ns,
            "bucket": self.bucket,
            "source_label": self.source_label,
            "snapshot_sha256": self.snapshot_sha256,
            "source_event_count": self.source_event_count,
            "chunk_size": self.chunk_size,
            "total_plaintext_bytes": self.total_plaintext_bytes,
            "aead": self.aead,
            "kdf": self.kdf,
            "active_key_id": self.active_key_id,
            "merkle_root_hex": self.merkle_root_hex,
            "dr_environment_class": self.dr_environment_class,
            "transport_class": self.transport_class,
            "files": [
                {"relative_path": f.relative_path, "sha256": f.sha256, "size_bytes": f.size_bytes}
                for f in self.files
            ],
            "chunks": [json.loads(c.canonical_bytes()) for c in self.chunks],
        }

    def canonical_bytes(self) -> bytes:
        return json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")


@dataclass(frozen=True)
class SignedDisasterRecoveryManifest:
    manifest: DisasterRecoveryManifest
    signature_hex: str
    algorithm: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest": self.manifest.to_dict(),
            "signature_hex": self.signature_hex,
            "algorithm": self.algorithm,
        }

    def to_json_bytes(self) -> bytes:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SignedDisasterRecoveryManifest:
        m = data["manifest"]
        chunks = tuple(
            EncryptedChunkRecord(
                index=int(c["index"]),
                object_key=str(c["object_key"]),
                nonce_hex=str(c["nonce_hex"]),
                key_id=str(c["key_id"]),
                plaintext_sha256=str(c["plaintext_sha256"]),
                plaintext_size=int(c["plaintext_size"]),
                ciphertext_sha256=str(c["ciphertext_sha256"]),
                ciphertext_size=int(c["ciphertext_size"]),
                leaf_hash_hex=str(c.get("leaf_hash_hex", "")),
            )
            for c in m["chunks"]
        )
        manifest = DisasterRecoveryManifest(
            manifest_version=int(m["manifest_version"]),
            backup_id=str(m["backup_id"]),
            created_at_ns=int(m["created_at_ns"]),
            bucket=str(m["bucket"]),
            source_label=str(m["source_label"]),
            snapshot_sha256=str(m["snapshot_sha256"]),
            source_event_count=int(m["source_event_count"]),
            chunk_size=int(m["chunk_size"]),
            total_plaintext_bytes=int(m["total_plaintext_bytes"]),
            aead=str(m["aead"]),
            kdf=str(m["kdf"]),
            active_key_id=str(m["active_key_id"]),
            merkle_root_hex=str(m["merkle_root_hex"]),
            dr_environment_class=str(m["dr_environment_class"]),  # type: ignore[arg-type]
            transport_class=str(m["transport_class"]),
            files=tuple(
                BundleFileEntry(
                    relative_path=str(f["relative_path"]),
                    sha256=str(f["sha256"]),
                    size_bytes=int(f["size_bytes"]),
                )
                for f in m["files"]
            ),
            chunks=chunks,
        )
        return cls(
            manifest=manifest,
            signature_hex=str(data["signature_hex"]),
            algorithm=str(data["algorithm"]),
        )


class DRManifestSigner(Protocol):
    @property
    def algorithm(self) -> str: ...

    def sign(self, payload: bytes) -> str: ...

    def verify(self, payload: bytes, signature_hex: str) -> bool: ...


class HmacManifestSigner:
    """HMAC-SHA256 manifest signer/verifier (symmetric, CI-friendly)."""

    algorithm: Final[str] = "HMAC-SHA256"

    def __init__(self, key: bytes) -> None:
        if len(key) < 16:
            raise ValueError("HMAC manifest key must be at least 16 bytes")
        self._key = bytes(key)

    def __repr__(self) -> str:
        return "HmacManifestSigner(key=<redacted>)"

    def sign(self, payload: bytes) -> str:
        return hmac.new(self._key, payload, hashlib.sha256).hexdigest()

    def verify(self, payload: bytes, signature_hex: str) -> bool:
        return hmac.compare_digest(self.sign(payload), signature_hex)


class Ed25519ManifestSigner:
    """Ed25519 manifest signer (holder of the private key)."""

    algorithm: Final[str] = "Ed25519"

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._private_key = private_key

    def __repr__(self) -> str:
        return "Ed25519ManifestSigner(private_key=<redacted>)"

    def public_key_pem(self) -> bytes:
        return self._private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    def sign(self, payload: bytes) -> str:
        return self._private_key.sign(payload).hex()

    def verify(self, payload: bytes, signature_hex: str) -> bool:
        try:
            self._private_key.public_key().verify(bytes.fromhex(signature_hex), payload)
        except (InvalidSignature, ValueError):
            return False
        return True


class Ed25519ManifestVerifier:
    """Ed25519 manifest verifier holding only the public key."""

    algorithm: Final[str] = "Ed25519"

    def __init__(self, public_key: Ed25519PublicKey) -> None:
        self._public_key = public_key

    def sign(self, payload: bytes) -> str:  # pragma: no cover - verifiers never sign
        raise ManifestSignatureError("Ed25519ManifestVerifier cannot sign")

    def verify(self, payload: bytes, signature_hex: str) -> bool:
        try:
            self._public_key.verify(bytes.fromhex(signature_hex), payload)
        except (InvalidSignature, ValueError):
            return False
        return True


# --------------------------------------------------------------------------- #
# Deterministic bundle stream
# --------------------------------------------------------------------------- #


def bundle_stream(source_dir: Path) -> tuple[bytes, tuple[BundleFileEntry, ...]]:
    """Concatenate every regular file under ``source_dir`` in a canonical order.

    Layout per file: ``CHUNK_HEADER_MAGIC || rel_path || NUL || size || NUL ||
    sha256 || LF || bytes``. Symlinks and special files are refused
    (``os.lstat``), paths are sorted by their POSIX relative path, so the
    stream — and therefore every chunk boundary — is reproducible.
    """
    root = Path(source_dir)
    if not root.is_dir() or root.is_symlink():
        raise DrReplicationError(f"source {root} is not a directory")
    entries: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
        for name in sorted(filenames):
            full = Path(dirpath) / name
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            entries.append((full.relative_to(root).as_posix(), full))
    pieces: list[bytes] = []
    files: list[BundleFileEntry] = []
    for rel, full in sorted(entries):
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(full, flags)
        with os.fdopen(fd, "rb") as handle:
            data = handle.read()
        digest = hashlib.sha256(data).hexdigest()
        header = (
            CHUNK_HEADER_MAGIC
            + rel.encode("utf-8")
            + b"\x00"
            + str(len(data)).encode("ascii")
            + b"\x00"
            + digest.encode("ascii")
            + b"\n"
        )
        pieces.append(header)
        pieces.append(data)
        files.append(BundleFileEntry(relative_path=rel, sha256=digest, size_bytes=len(data)))
    return b"".join(pieces), tuple(files)


def parse_bundle_stream(stream: bytes) -> tuple[tuple[BundleFileEntry, ...], tuple[bytes, ...]]:
    """Split a bundle stream back into ``(entries, payloads)``; fail closed."""
    entries: list[BundleFileEntry] = []
    payloads: list[bytes] = []
    pos = 0
    while pos < len(stream):
        if stream[pos : pos + len(CHUNK_HEADER_MAGIC)] != CHUNK_HEADER_MAGIC:
            raise TamperOrTruncationError(f"bundle header magic missing at offset {pos}")
        pos += len(CHUNK_HEADER_MAGIC)
        nl = stream.find(b"\n", pos)
        if nl < 0:
            raise TamperOrTruncationError("bundle header is truncated")
        header = stream[pos:nl].split(b"\x00")
        if len(header) != 3:
            raise TamperOrTruncationError("bundle header is malformed")
        rel = header[0].decode("utf-8")
        size = int(header[1])
        digest = header[2].decode("ascii")
        pos = nl + 1
        if pos + size > len(stream):
            raise TamperOrTruncationError(f"bundle payload for {rel!r} is truncated")
        payload = stream[pos : pos + size]
        pos += size
        if hashlib.sha256(payload).hexdigest() != digest:
            raise TamperOrTruncationError(f"bundle payload for {rel!r} failed SHA-256")
        entries.append(BundleFileEntry(relative_path=rel, sha256=digest, size_bytes=size))
        payloads.append(payload)
    return tuple(entries), tuple(payloads)


def _safe_relative_path(rel: str) -> Path:
    if not rel or rel.startswith("/") or ".." in Path(rel).parts or "\x00" in rel:
        raise TamperOrTruncationError(f"unsafe relative path in bundle: {rel!r}")
    return Path(rel)


def _derive_chunk_key(kek: KeyMaterial, backup_id: str, index: int) -> bytes:
    info = b"nexus-dr-aead-v1|" + struct.pack(">Q", index)
    hkdf = HKDF(
        algorithm=hashes.SHA256(), length=KEY_BYTES, salt=backup_id.encode("utf-8"), info=info
    )
    return hkdf.derive(kek.material)


def _chunk_aad(
    backup_id: str, index: int, key_id: str, plaintext_sha256: str, plaintext_size: int
) -> bytes:
    return json.dumps(
        {
            "backup_id": backup_id,
            "index": index,
            "key_id": key_id,
            "plaintext_sha256": plaintext_sha256,
            "plaintext_size": plaintext_size,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


# --------------------------------------------------------------------------- #
# Replicator
# --------------------------------------------------------------------------- #


class RemoteCasReplicator:
    """Chunked AEAD replication of a snapshot directory into a remote CAS."""

    def __init__(
        self,
        *,
        key_provider: DrKeyProvider,
        transport: RemoteObjectStoreTransportProtocol,
        signer: DRManifestSigner,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        nonce_factory: Callable[[], bytes] = lambda: os.urandom(NONCE_BYTES),
        environment_class: DrEnvironmentClass | None = None,
    ) -> None:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self._keys = key_provider
        self._transport = transport
        self._signer = signer
        self._chunk_size = chunk_size
        self._nonce_factory = nonce_factory
        self._environment_class = environment_class

    @property
    def transport(self) -> RemoteObjectStoreTransportProtocol:
        return self._transport

    def create_backup(
        self,
        *,
        source_dir: Path,
        bucket: str,
        backup_id: str,
        snapshot_sha256: str,
        source_event_count: int,
        created_at_ns: int,
        source_label: str = "snapshot",
    ) -> SignedDisasterRecoveryManifest:
        if not bucket or not backup_id:
            raise ValueError("bucket and backup_id are required")
        environment_class = (
            self._environment_class
            if self._environment_class is not None
            else getattr(self._transport, "environment_class", CLEAN_ROOM)
        )
        if environment_class not in (CLEAN_ROOM, LIVE_CLOUD):
            raise ValueError(f"unknown dr_environment_class {environment_class!r}")
        if (
            environment_class == LIVE_CLOUD
            and getattr(self._transport, "environment_class", CLEAN_ROOM) != LIVE_CLOUD
        ):
            # Invariant 8: a clean-room transport can never label itself live.
            raise DrReplicationError(
                "LIVE_CLOUD_PROVIDER_VERIFIED requires a transport that declares live credentials"
            )
        stream, files = bundle_stream(source_dir)
        active = _resolve_key(self._keys, self._keys.active_key_id)
        chunks: list[EncryptedChunkRecord] = []
        # An empty stream still yields one empty chunk so the manifest is never chunk-less.
        for index, start in enumerate(range(0, max(len(stream), 1), self._chunk_size)):
            plaintext = stream[start : start + self._chunk_size]
            nonce = bytes(self._nonce_factory())
            if len(nonce) != NONCE_BYTES:
                raise DrReplicationError("nonce factory must produce exactly 96 bits")
            psha = hashlib.sha256(plaintext).hexdigest()
            key = AESGCM(_derive_chunk_key(active, backup_id, index))
            aad = _chunk_aad(backup_id, index, active.key_id, psha, len(plaintext))
            ciphertext = key.encrypt(nonce, plaintext, aad)
            object_key = f"{backup_id}/chunks/chunk-{index:06d}.bin"
            stored = self._transport.put_object(bucket, object_key, ciphertext)
            if stored.sha256_hex != hashlib.sha256(
                ciphertext
            ).hexdigest() or stored.size_bytes != len(ciphertext):
                raise TamperOrTruncationError(f"transport stored {object_key} incorrectly")
            record = EncryptedChunkRecord(
                index=index,
                object_key=object_key,
                nonce_hex=nonce.hex(),
                key_id=active.key_id,
                plaintext_sha256=psha,
                plaintext_size=len(plaintext),
                ciphertext_sha256=stored.sha256_hex,
                ciphertext_size=stored.size_bytes,
            )
            chunks.append(record.with_leaf())
        leaves = tuple(c.canonical_bytes() for c in chunks)
        tree = MerkleAuditTree(leaves)
        for index, proof in enumerate(tree.inclusion_proof(i) for i in range(len(leaves))):
            if not MerkleAuditTree.verify_inclusion_proof(  # pragma: no cover - tree invariant
                leaf=chunks[index].canonical_bytes(),
                index=index,
                tree_size=len(leaves),
                proof=proof,
                root=tree.root,
            ):
                raise TamperOrTruncationError("self-verification of the Merkle audit tree failed")
            self._transport.put_object(
                bucket,
                f"{backup_id}/proofs/proof-{index:06d}.json",
                json.dumps([p.hex() for p in proof]).encode(),
            )
        manifest = DisasterRecoveryManifest(
            manifest_version=1,
            backup_id=backup_id,
            created_at_ns=created_at_ns,
            bucket=bucket,
            source_label=source_label,
            snapshot_sha256=snapshot_sha256,
            source_event_count=source_event_count,
            chunk_size=self._chunk_size,
            total_plaintext_bytes=len(stream),
            aead="AES-256-GCM",
            kdf="HKDF-SHA256",
            active_key_id=active.key_id,
            merkle_root_hex=tree.root_hex(),
            dr_environment_class=environment_class,
            transport_class=type(self._transport).__name__,
            files=files,
            chunks=tuple(chunks),
        )
        signed = SignedDisasterRecoveryManifest(
            manifest=manifest,
            signature_hex=self._signer.sign(manifest.canonical_bytes()),
            algorithm=self._signer.algorithm,
        )
        self._transport.put_object(bucket, f"{backup_id}/manifest.json", signed.to_json_bytes())
        return signed


# --------------------------------------------------------------------------- #
# Clean-room restore drill
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DRDrillVerificationReport:
    backup_id: str
    dr_environment_class: DrEnvironmentClass
    transport_class: str
    signature_algorithm: str
    signature_verified: bool
    chunk_count: int
    chunks_aead_verified: int
    merkle_proofs_verified: int
    merkle_root_hex: str
    bytes_restored: int
    files_restored: int
    restored_sha256s: Mapping[str, str] = field(default_factory=dict)
    target_dir: str = ""
    relational_integrity_ok: bool = False
    relational_databases_checked: int = 0
    provenance_dag_ok: bool = False
    provenance_events_checked: int = 0
    restored_event_count: int = 0
    rto_ms: float = 0.0
    rpo_events: int = 0
    rpo_ok: bool = False
    passed: bool = False
    checks: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "backup_id": self.backup_id,
            "dr_environment_class": self.dr_environment_class,
            "transport_class": self.transport_class,
            "signature_algorithm": self.signature_algorithm,
            "signature_verified": self.signature_verified,
            "chunk_count": self.chunk_count,
            "chunks_aead_verified": self.chunks_aead_verified,
            "merkle_proofs_verified": self.merkle_proofs_verified,
            "merkle_root_hex": self.merkle_root_hex,
            "bytes_restored": self.bytes_restored,
            "files_restored": self.files_restored,
            "restored_sha256s": dict(self.restored_sha256s),
            "target_dir": self.target_dir,
            "relational_integrity_ok": self.relational_integrity_ok,
            "relational_databases_checked": self.relational_databases_checked,
            "provenance_dag_ok": self.provenance_dag_ok,
            "provenance_events_checked": self.provenance_events_checked,
            "restored_event_count": self.restored_event_count,
            "rto_ms": round(self.rto_ms, 3),
            "rpo_events": self.rpo_events,
            "rpo_ok": self.rpo_ok,
            "passed": self.passed,
            "checks": list(self.checks),
        }


def _verify_sqlite_restore(path: Path) -> tuple[bool, bool, int]:
    """Return (foreign keys ok, provenance DAG ok, events checked) for a restored DB."""
    # A directory that merely ends in ``.sqlite3`` cannot be opened read-only.
    # (Unreachable through the drill: the file was just created O_EXCL|O_NOFOLLOW.)
    if path.is_dir():  # pragma: no cover - defensive
        return False, False, 0
    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        fk_ok = not fk_rows
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or str(integrity[0]).lower() != "ok":
            fk_ok = False
        has_events = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'causal_events'"
            ).fetchone()
            is not None
        )
        if not has_events:
            return fk_ok, True, 0
        rows = conn.execute("SELECT event_id, depends_on FROM causal_events").fetchall()
        ids = {str(r[0]) for r in rows}
        dag_ok = all(r[1] is None or str(r[1]) in ids for r in rows)
        return fk_ok, dag_ok, len(rows)
    except sqlite3.Error:
        return False, False, 0
    finally:
        conn.close()


def _write_file_exclusive(root: Path, rel: str, data: bytes) -> None:
    target = root / _safe_relative_path(rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def execute_clean_room_restore_drill(
    manifest: SignedDisasterRecoveryManifest,
    *,
    remote_store: RemoteObjectStoreTransportProtocol,
    target_dir: Path,
    key_provider: DrKeyProvider,
    signer: DRManifestSigner,
    live_event_count: int,
    clock_ns: Callable[[], int] = time.perf_counter_ns,
    proofs_from_store: bool = True,
) -> DRDrillVerificationReport:
    """Restore ``manifest`` into the fresh ``target_dir`` and verify everything.

    Fails closed (:class:`TamperOrTruncationError` /
    :class:`ManifestSignatureError` / :class:`RestoreTargetError`) on the first
    inconsistency: signature, chunk count, Merkle root recomputed from the
    chunk records, every per-chunk inclusion proof (recomputed and, when
    present in the store, cross-checked against the stored proof), the AEAD
    tag, the plaintext SHA-256 and size, the bundle framing, the restored
    files' SHA-256, the relational integrity of restored SQLite databases and
    the provenance DAG. A refused drill leaves nothing behind: the target
    directory is removed again so no half-verified restore can be mistaken
    for a clean one.
    """
    target = Path(target_dir)
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise RestoreTargetError(f"restore target {target} is not a fresh empty directory")
    try:
        return _restore_and_verify(
            manifest,
            remote_store=remote_store,
            target=target,
            key_provider=key_provider,
            signer=signer,
            live_event_count=live_event_count,
            clock_ns=clock_ns,
            proofs_from_store=proofs_from_store,
        )
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise


def _restore_and_verify(
    manifest: SignedDisasterRecoveryManifest,
    *,
    remote_store: RemoteObjectStoreTransportProtocol,
    target: Path,
    key_provider: DrKeyProvider,
    signer: DRManifestSigner,
    live_event_count: int,
    clock_ns: Callable[[], int],
    proofs_from_store: bool,
) -> DRDrillVerificationReport:
    checks: list[str] = []
    started = clock_ns()

    m = manifest.manifest
    if not signer.verify(m.canonical_bytes(), manifest.signature_hex):
        raise ManifestSignatureError("manifest signature does not verify")
    if manifest.algorithm != signer.algorithm:
        raise ManifestSignatureError(
            f"manifest algorithm {manifest.algorithm!r} != verifier {signer.algorithm!r}"
        )
    # Only an authenticated manifest may materialise a target directory.
    target.mkdir(parents=True, exist_ok=True)
    checks.append("signature=OK")

    transport_class = getattr(remote_store, "environment_class", CLEAN_ROOM)
    if m.dr_environment_class == LIVE_CLOUD and transport_class != LIVE_CLOUD:
        raise TamperOrTruncationError(
            "manifest claims LIVE_CLOUD_PROVIDER_VERIFIED but the transport is a clean room"
        )
    checks.append(f"environment_class={m.dr_environment_class}")

    chunk_records = tuple(sorted(m.chunks, key=lambda c: c.index))
    if [c.index for c in chunk_records] != list(range(len(chunk_records))):
        raise TamperOrTruncationError("manifest chunk indices are not contiguous")
    leaves = tuple(c.canonical_bytes() for c in chunk_records)
    tree = MerkleAuditTree(leaves)
    if not hmac.compare_digest(tree.root_hex(), m.merkle_root_hex):
        raise TamperOrTruncationError(
            "Merkle root recomputed from chunk records does not match manifest"
        )
    checks.append("merkle_root=OK")

    if m.aead != "AES-256-GCM" or m.kdf != "HKDF-SHA256":
        raise TamperOrTruncationError(f"unsupported AEAD/KDF {m.aead}/{m.kdf}")

    plaintext_parts: list[bytes] = []
    total_cipher = 0
    for record in chunk_records:
        proof = tree.inclusion_proof(record.index)
        if not MerkleAuditTree.verify_inclusion_proof(  # pragma: no cover - tree invariant
            leaf=record.canonical_bytes(),
            index=record.index,
            tree_size=len(leaves),
            proof=proof,
            root=tree.root,
        ):
            raise TamperOrTruncationError(f"chunk {record.index} inclusion proof failed")
        if proofs_from_store:
            proof_key = f"{m.backup_id}/proofs/proof-{record.index:06d}.json"
            if remote_store.object_exists(m.bucket, proof_key):
                stored_proof = tuple(
                    bytes.fromhex(p)
                    for p in json.loads(
                        remote_store.get_object(m.bucket, proof_key).decode("utf-8")
                    )
                )
                if stored_proof != proof:
                    raise TamperOrTruncationError(
                        f"chunk {record.index} stored proof disagrees with tree"
                    )
        try:
            ciphertext = remote_store.get_object(m.bucket, record.object_key)
        except (KeyError, ConnectionError) as exc:
            raise TamperOrTruncationError(f"chunk {record.index} unavailable: {exc}") from exc
        if len(ciphertext) != record.ciphertext_size:
            raise TamperOrTruncationError(f"chunk {record.index} ciphertext truncated")
        if not hmac.compare_digest(
            hashlib.sha256(ciphertext).hexdigest(), record.ciphertext_sha256
        ):
            raise TamperOrTruncationError(f"chunk {record.index} ciphertext SHA-256 mismatch")
        key_material = _resolve_key(key_provider, record.key_id)
        nonce = bytes.fromhex(record.nonce_hex)
        if len(nonce) != NONCE_BYTES:
            raise TamperOrTruncationError(f"chunk {record.index} nonce is not 96 bits")
        aad = _chunk_aad(
            m.backup_id, record.index, record.key_id, record.plaintext_sha256, record.plaintext_size
        )
        try:
            plaintext = AESGCM(_derive_chunk_key(key_material, m.backup_id, record.index)).decrypt(
                nonce, ciphertext, aad
            )
        except InvalidTag as exc:
            raise TamperOrTruncationError(
                f"chunk {record.index} AEAD tag verification failed"
            ) from exc
        if len(
            plaintext
        ) != record.plaintext_size or not hmac.compare_digest(  # pragma: no cover - AAD-bound
            hashlib.sha256(plaintext).hexdigest(), record.plaintext_sha256
        ):
            raise TamperOrTruncationError(f"chunk {record.index} plaintext SHA-256 mismatch")
        plaintext_parts.append(plaintext)
        total_cipher += len(ciphertext)
    checks.append(f"chunks={len(chunk_records)} aead=OK proofs=OK ciphertext_bytes={total_cipher}")

    entries, payloads = parse_bundle_stream(b"".join(plaintext_parts))
    if entries != m.files:
        raise TamperOrTruncationError("bundle file table does not match manifest")
    restored: dict[str, str] = {}
    for entry, payload in zip(entries, payloads, strict=True):
        if (  # pragma: no cover - the bundle parser verified every payload already
            hashlib.sha256(payload).hexdigest() != entry.sha256 or len(payload) != entry.size_bytes
        ):
            raise TamperOrTruncationError(f"restored file {entry.relative_path!r} failed SHA-256")
        _write_file_exclusive(target, entry.relative_path, payload)
        restored[entry.relative_path] = entry.sha256
    checks.append(f"files={len(entries)} sha256=OK")

    fk_all_ok = True
    dag_all_ok = True
    databases = 0
    events_checked = 0
    for entry in entries:
        if entry.relative_path.endswith(".sqlite3"):
            databases += 1
            fk_ok, dag_ok, n_events = _verify_sqlite_restore(target / entry.relative_path)
            fk_all_ok = fk_all_ok and fk_ok
            dag_all_ok = dag_all_ok and dag_ok
            events_checked += n_events
            if n_events and n_events != m.source_event_count:
                raise TamperOrTruncationError(
                    f"restored ledger has {n_events} events, manifest recorded "
                    f"{m.source_event_count}"
                )
    if not fk_all_ok or not dag_all_ok:
        raise TamperOrTruncationError(
            "restored relational state failed integrity or provenance DAG checks"
        )
    checks.append(
        f"sqlite_databases={databases} foreign_keys=OK provenance_dag=OK events={events_checked}"
    )

    rpo_events = max(0, int(live_event_count) - int(m.source_event_count))
    finished = clock_ns()
    rto_ms = max(0.0, (finished - started) / 1_000_000.0)
    report = DRDrillVerificationReport(
        backup_id=m.backup_id,
        dr_environment_class=m.dr_environment_class,
        transport_class=m.transport_class,
        signature_algorithm=manifest.algorithm,
        signature_verified=True,
        chunk_count=len(chunk_records),
        chunks_aead_verified=len(chunk_records),
        merkle_proofs_verified=len(chunk_records),
        merkle_root_hex=m.merkle_root_hex,
        bytes_restored=m.total_plaintext_bytes,
        files_restored=len(entries),
        restored_sha256s=MappingProxyType(dict(restored)),
        target_dir=str(target),
        relational_integrity_ok=True,
        relational_databases_checked=databases,
        provenance_dag_ok=True,
        provenance_events_checked=events_checked,
        restored_event_count=events_checked,
        rto_ms=rto_ms,
        rpo_events=rpo_events,
        rpo_ok=rpo_events == 0,
        passed=rpo_events == 0,
        checks=tuple(checks),
    )
    return report
