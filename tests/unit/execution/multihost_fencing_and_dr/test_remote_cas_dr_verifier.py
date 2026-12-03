"""Wave 7 remote CAS disaster recovery (``remote_cas_dr_verifier``).

AES-256-GCM per-chunk encryption with 96-bit nonces and HKDF-SHA256 per-chunk
keys, RFC 6962 Merkle audit proofs, HMAC-SHA256 / Ed25519-signed manifests and
a clean-room restore drill that fails closed on the first inconsistency —
tamper, truncation, drop or network error — with an honest
``dr_environment_class`` label (a clean-room transport can never claim live).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from nexus_ai_agent.connect.key_provider import StaticKeyRing
from nexus_ai_agent.execution.multihost_fencing_and_dr import chandy_lamport_snapshot as cls
from nexus_ai_agent.execution.multihost_fencing_and_dr import remote_cas_dr_verifier as dr

KEK_1 = b"wave7-kek-one-0123456789abcdefgh"  # 32 bytes
KEK_2 = b"wave7-kek-two-0123456789abcdefgh"
HMAC_KEY = b"wave7-manifest-hmac-key-0123456789"
BUCKET = "nexus-dr"
BACKUP_ID = "backup-0001"
CREATED_NS = 1_700_000_000_000_000_000
SNAPSHOT_SHA = "ab" * 32


class CounterNonces:
    """Deterministic 96-bit nonces: identical inputs give identical backups."""

    def __init__(self) -> None:
        self.counter = 0

    def __call__(self) -> bytes:
        self.counter += 1
        return self.counter.to_bytes(12, "big")


def _ring(active: str = "kek-1", keys: tuple[str, ...] = ("kek-1",)) -> StaticKeyRing:
    material = {"kek-1": KEK_1, "kek-2": KEK_2}
    return StaticKeyRing({k: material[k] for k in keys}, active_key_id=active)


@pytest.fixture()
def source_dir(tmp_path: Path) -> Path:
    """A snapshot directory holding a real SQLite backup plus two plain files."""
    with cls.SnapshotLedger(tmp_path / "ledger.sqlite3") as ledger:
        previous: str | None = None
        for index in range(5):
            event = ledger.record_event(
                event_id=f"evt-{index}",
                event_type=cls.EventType.STATE_COMMIT,
                resource_key="asset/hero",
                payload=f"p{index}".encode(),
                depends_on=previous,
            )
            previous = event.event_id
        ledger.capture_snapshot(destination_dir=tmp_path / "snapshot")
    (tmp_path / "snapshot" / "notes.txt").write_text("wave 7 dr drill\n", encoding="utf-8")
    (tmp_path / "snapshot" / "sub").mkdir()
    (tmp_path / "snapshot" / "sub" / "bin.dat").write_bytes(bytes(range(256)) * 3)
    return tmp_path / "snapshot"


def _replicator(
    *,
    transport: dr.RemoteObjectStoreTransportProtocol | None = None,
    signer: dr.DRManifestSigner | None = None,
    chunk_size: int = 1024,
    ring: StaticKeyRing | None = None,
    nonces: Any = None,
    environment_class: dr.DrEnvironmentClass | None = None,
) -> dr.RemoteCasReplicator:
    return dr.RemoteCasReplicator(
        key_provider=ring or _ring(),
        transport=transport or dr.LocalObjectStoreEmulator(part_size=4096),
        signer=signer or dr.HmacManifestSigner(HMAC_KEY),
        chunk_size=chunk_size,
        nonce_factory=nonces or CounterNonces(),
        environment_class=environment_class,
    )


def _backup_kwargs(source: Path, **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = dict(
        source_dir=source,
        bucket=BUCKET,
        backup_id=BACKUP_ID,
        snapshot_sha256=SNAPSHOT_SHA,
        source_event_count=5,
        created_at_ns=CREATED_NS,
        source_label="test",
    )
    kwargs.update(overrides)
    return kwargs


def _backup(
    *,
    source: Path,
    store: dr.LocalObjectStoreEmulator | None = None,
    signer: dr.DRManifestSigner | None = None,
    ring: StaticKeyRing | None = None,
    chunk_size: int = 1024,
) -> tuple[
    dr.SignedDisasterRecoveryManifest,
    dr.LocalObjectStoreEmulator,
    dr.DRManifestSigner,
    StaticKeyRing,
]:
    store = store or dr.LocalObjectStoreEmulator(part_size=4096)
    signer = signer or dr.HmacManifestSigner(HMAC_KEY)
    ring = ring or _ring()
    replicator = _replicator(transport=store, signer=signer, ring=ring, chunk_size=chunk_size)
    manifest = replicator.create_backup(**_backup_kwargs(source))
    return manifest, store, signer, ring


def _resign(
    manifest: dr.SignedDisasterRecoveryManifest, signer: dr.DRManifestSigner, **changes: Any
) -> dr.SignedDisasterRecoveryManifest:
    crafted = replace(manifest.manifest, **changes)
    return dr.SignedDisasterRecoveryManifest(
        manifest=crafted,
        signature_hex=signer.sign(crafted.canonical_bytes()),
        algorithm=signer.algorithm,
    )


def _resign_rooted(
    manifest: dr.SignedDisasterRecoveryManifest,
    signer: dr.DRManifestSigner,
    chunks: tuple[dr.EncryptedChunkRecord, ...],
) -> dr.SignedDisasterRecoveryManifest:
    """Re-sign ``chunks`` *and* recompute the Merkle root they imply (an attacker
    who controls the manifest would do exactly that to get past the tree)."""
    tree = dr.MerkleAuditTree(tuple(c.canonical_bytes() for c in chunks))
    return _resign(manifest, signer, chunks=chunks, merkle_root_hex=tree.root_hex())


# --------------------------------------------------------------------------- #
# RFC 6962 Merkle audit tree
# --------------------------------------------------------------------------- #
def test_merkle_tree_inclusion_proofs_follow_rfc6962() -> None:
    leaves = tuple(f"leaf-{i}".encode() for i in range(5))
    tree = dr.MerkleAuditTree(leaves)
    assert tree.tree_size == 5 and tree.leaves == leaves
    assert tree.root_hex() == tree.root.hex()
    # Leaf hash = SHA-256(0x00 || leaf); node hash = SHA-256(0x01 || left || right).
    assert dr.leaf_hash(b"x") == hashlib.sha256(b"\x00x").digest()
    assert dr.node_hash(b"l", b"r") == hashlib.sha256(b"\x01lr").digest()
    for index in range(5):
        proof = tree.inclusion_proof(index)
        assert dr.MerkleAuditTree.verify_inclusion_proof(
            leaf=leaves[index], index=index, tree_size=5, proof=proof, root=tree.root
        )
        assert not dr.MerkleAuditTree.verify_inclusion_proof(
            leaf=leaves[index] + b"!", index=index, tree_size=5, proof=proof, root=tree.root
        )
        assert not dr.MerkleAuditTree.verify_inclusion_proof(
            leaf=leaves[index], index=(index + 1) % 5, tree_size=5, proof=proof, root=tree.root
        )
    assert not dr.MerkleAuditTree.verify_inclusion_proof(
        leaf=leaves[0], index=0, tree_size=5, proof=(), root=tree.root
    )
    assert not dr.MerkleAuditTree.verify_inclusion_proof(
        leaf=leaves[0], index=5, tree_size=5, proof=tree.inclusion_proof(0), root=tree.root
    )
    assert not dr.MerkleAuditTree.verify_inclusion_proof(
        leaf=leaves[0], index=0, tree_size=0, proof=(), root=tree.root
    )
    # A proof that is one sibling too long is refused once the walk is exhausted.
    assert not dr.MerkleAuditTree.verify_inclusion_proof(
        leaf=leaves[0], index=0, tree_size=5, proof=(*tree.inclusion_proof(0), b"x"), root=tree.root
    )
    with pytest.raises(IndexError):
        tree.inclusion_proof(5)
    with pytest.raises(TypeError):
        tree.inclusion_proof(True)
    single = dr.MerkleAuditTree((b"only",))
    assert single.inclusion_proof(0) == ()
    assert dr.MerkleAuditTree.verify_inclusion_proof(
        leaf=b"only", index=0, tree_size=1, proof=(), root=single.root
    )
    assert dr.MerkleAuditTree(()).root == hashlib.sha256(b"").digest()
    # Same leaves, same root — the tree is a pure function of its leaves.
    assert dr.MerkleAuditTree(leaves).root == tree.root
    # RFC 6962 §2.1.3.2 worked example shape: in a 3-leaf tree the path from
    # leaf 2 to the root is the single sibling hash MTH[0,2); leaf 0 needs two.
    three = dr.MerkleAuditTree((b"a", b"b", b"c"))
    assert three.inclusion_proof(2) == (dr.node_hash(dr.leaf_hash(b"a"), dr.leaf_hash(b"b")),)
    assert len(three.inclusion_proof(0)) == 2


def test_s3_multipart_etag_matches_the_s3_formula() -> None:
    data = bytes(range(256)) * 64  # 16 KiB
    single, parts = dr.s3_multipart_etag(data, part_size=1 << 20)
    assert single == hashlib.md5(data).hexdigest() and parts == 1  # noqa: S324
    multi, parts = dr.s3_multipart_etag(data, part_size=4096)
    digests = b"".join(
        hashlib.md5(data[i : i + 4096]).digest()
        for i in range(0, len(data), 4096)  # noqa: S324
    )
    assert multi == f"{hashlib.md5(digests).hexdigest()}-{parts}" and parts == 4  # noqa: S324


# --------------------------------------------------------------------------- #
# the object-store emulator and its faults
# --------------------------------------------------------------------------- #
def test_local_object_store_emulator_stores_digests_and_fires_faults_once() -> None:
    store = dr.LocalObjectStoreEmulator(part_size=5)
    with pytest.raises(ValueError):
        dr.LocalObjectStoreEmulator(part_size=0)
    with pytest.raises(ValueError):
        store.put_object("", "k", b"")
    with pytest.raises(ValueError):
        store.put_object("b", "", b"")
    stored = store.put_object(BUCKET, "a/b.bin", b"hello world")
    assert stored.sha256_hex == hashlib.sha256(b"hello world").hexdigest()
    assert stored.size_bytes == 11 and stored.multipart is True and stored.part_count == 3
    assert stored.etag.endswith("-3")
    assert store.object_exists(BUCKET, "a/b.bin") and not store.object_exists(BUCKET, "zzz")
    assert store.list_objects(BUCKET, "a/") == ("a/b.bin",)
    assert store.list_objects("other", "") == ()
    assert store.stored_keys() == (f"{BUCKET}/a/b.bin",)
    assert store.get_object(BUCKET, "a/b.bin") == b"hello world"
    assert (store.put_count, store.get_count) == (1, 1)
    with pytest.raises(KeyError):
        store.get_object(BUCKET, "missing")

    store.inject_fault(dr.DrFault(kind=dr.DrFaultKind.TRUNCATE, key_contains="b.bin"))
    assert len(store.pending_faults()) == 1
    assert store.get_object(BUCKET, "a/b.bin") == b"hello worl"
    assert store.pending_faults() == ()  # fired once, store untouched
    store.inject_fault(dr.DrFault(kind=dr.DrFaultKind.BIT_FLIP, key_contains="b.bin"))
    assert store.get_object(BUCKET, "a/b.bin") == b"hello worle"  # last byte flipped
    store.inject_fault(dr.DrFault(kind=dr.DrFaultKind.DROP, key_contains="b.bin"))
    with pytest.raises(KeyError, match="dropped"):
        store.get_object(BUCKET, "a/b.bin")
    assert not store.object_exists(BUCKET, "a/b.bin")
    store.put_object(BUCKET, "a/b.bin", b"again")
    store.inject_fault(dr.DrFault(kind=dr.DrFaultKind.NETWORK_ERROR, key_contains="b.bin"))
    with pytest.raises(ConnectionError):
        store.get_object(BUCKET, "a/b.bin")
    # A fault that never matches a key stays pending.
    store.inject_fault(dr.DrFault(kind=dr.DrFaultKind.TRUNCATE, key_contains="nomatch"))
    assert store.get_object(BUCKET, "a/b.bin") == b"again"
    assert len(store.pending_faults()) == 1
    store.mutate_object(BUCKET, "a/b.bin", lambda payload: payload + b"!")
    assert store.get_object(BUCKET, "a/b.bin") == b"again!"
    store.delete_object(BUCKET, "a/b.bin")
    store.delete_object(BUCKET, "a/b.bin")  # idempotent
    assert store.stored_keys() == ()


# --------------------------------------------------------------------------- #
# signers and key material
# --------------------------------------------------------------------------- #
def test_hmac_signer_redacts_and_verifies_constant_time() -> None:
    with pytest.raises(ValueError):
        dr.HmacManifestSigner(b"short")
    signer = dr.HmacManifestSigner(HMAC_KEY)
    assert "redacted" in repr(signer) and HMAC_KEY.decode() not in repr(signer)
    signature = signer.sign(b"payload")
    assert len(signature) == 64
    assert signer.verify(b"payload", signature)
    assert not signer.verify(b"payload!", signature)
    assert not signer.verify(b"payload", "00" * 32)


def _flip_signature_byte(signature_hex: str, index: int) -> str:
    """XOR 0x01 into byte ``index`` of a hex signature: a *guaranteed* change.

    Replacing the final byte with a constant (``sig[:-2] + "00"``) is not a
    change when that byte already is 0x00 -- and for Ed25519 the final byte is
    the most significant byte of ``S < L ~ 2^252``, so it is 0x00 for about one
    signature in sixteen (measured 120/2000 = 6.0 %).  With that pattern the
    "tamper" was a silent no-op and this test failed 5 times in 100 runs.
    """
    raw = bytearray(bytes.fromhex(signature_hex))
    raw[index] ^= 0x01
    return bytes(raw).hex()


def _hex_with_last_byte(value: int) -> str:
    """A 64-byte hex signature body whose final byte is ``value``."""
    return "22" * 63 + f"{value:02x}"


def test_signature_tamper_is_a_change_for_every_value_of_the_last_byte() -> None:
    # The old pattern is a no-op for exactly one of the 256 possible last bytes ...
    old_pattern_no_ops = [
        value
        for value in range(256)
        if _hex_with_last_byte(value)[:-2] + "00" == _hex_with_last_byte(value)
    ]
    assert old_pattern_no_ops == [0]
    # ... while an XOR can never be a no-op, whatever the byte already was.
    for value in range(256):
        signature = _hex_with_last_byte(value)
        tampered = _flip_signature_byte(signature, 63)
        assert tampered != signature, value
        assert len(tampered) == len(signature) == 128
        assert bytes.fromhex(tampered)[-1] == value ^ 0x01
        # Every other byte is left alone.
        assert tampered[:-2] == signature[:-2]


def test_ed25519_signer_and_verifier() -> None:
    private = Ed25519PrivateKey.generate()
    signer = dr.Ed25519ManifestSigner(private)
    assert "redacted" in repr(signer)
    assert signer.public_key_pem().startswith(b"-----BEGIN PUBLIC KEY-----")
    signature = signer.sign(b"payload")
    assert signer.verify(b"payload", signature)
    assert not signer.verify(b"payload", "zz")  # not hex
    assert not signer.verify(b"other", signature)
    verifier = dr.Ed25519ManifestVerifier(private.public_key())
    assert verifier.algorithm == "Ed25519" and verifier.verify(b"payload", signature)
    # A tamper must be a guaranteed change, asserted before the negative check:
    # one XORed bit at the first/last byte of R (0, 31) and of S (32, 63).  The
    # former ``signature[:-2] + "00"`` was a no-op whenever S's top byte already
    # was 0x00 (~1/16 of signatures) and then verify legitimately returned True.
    for index in (0, 31, 32, 63):
        tampered = _flip_signature_byte(signature, index)
        assert tampered != signature, index
        assert not verifier.verify(b"payload", tampered), index
    with pytest.raises(dr.ManifestSignatureError):
        verifier.sign(b"payload")


def test_key_material_validation_and_redaction() -> None:
    with pytest.raises(dr.DrKeyringError, match="key_id"):
        dr.KeyMaterial(key_id="", material=KEK_1)
    with pytest.raises(dr.DrKeyringError, match="key_id"):
        dr.KeyMaterial(key_id="kéy", material=KEK_1)
    with pytest.raises(dr.DrKeyringError, match="bits"):
        dr.KeyMaterial(key_id="k", material=b"short")
    material = dr.KeyMaterial(key_id="k", material=KEK_1)
    assert "redacted" in repr(material) and str(material) == repr(material)


class _RefusingKeyProvider:
    active_key_id = "gone"

    def key(self, key_id: str) -> Any:
        raise KeyError(key_id)


def test_replicator_refuses_a_missing_kek_and_validates_its_arguments(source_dir: Path) -> None:
    store = dr.LocalObjectStoreEmulator()
    with pytest.raises(ValueError, match="chunk_size"):
        dr.RemoteCasReplicator(
            key_provider=_ring(),
            transport=store,
            signer=dr.HmacManifestSigner(HMAC_KEY),
            chunk_size=0,
        )
    with pytest.raises(dr.DrKeyringError, match="not available"):
        dr.RemoteCasReplicator(
            key_provider=_RefusingKeyProvider(),
            transport=store,
            signer=dr.HmacManifestSigner(HMAC_KEY),
            chunk_size=512,
        ).create_backup(**_backup_kwargs(source_dir))
    replicator = _replicator(transport=store)
    assert replicator.transport is store
    with pytest.raises(ValueError, match="bucket and backup_id"):
        replicator.create_backup(**_backup_kwargs(source_dir, backup_id=""))
    with pytest.raises(dr.DrReplicationError, match="not a directory"):
        replicator.create_backup(**_backup_kwargs(source_dir / "missing"))
    with pytest.raises(dr.DrReplicationError, match="LIVE_CLOUD"):
        _replicator(environment_class=dr.LIVE_CLOUD).create_backup(**_backup_kwargs(source_dir))
    with pytest.raises(ValueError, match="dr_environment_class"):
        _replicator(environment_class="MARS").create_backup(  # type: ignore[arg-type]
            **_backup_kwargs(source_dir)
        )
    with pytest.raises(dr.DrReplicationError, match="96 bits"):
        _replicator(nonces=lambda: b"short").create_backup(**_backup_kwargs(source_dir))

    class _BadTransport(dr.LocalObjectStoreEmulator):
        def put_object(self, bucket: str, key: str, data: bytes) -> dr.StoredObject:
            stored = super().put_object(bucket, key, data)
            return replace(stored, sha256_hex="00" * 32)

    with pytest.raises(dr.TamperOrTruncationError, match="stored"):
        _replicator(transport=_BadTransport()).create_backup(**_backup_kwargs(source_dir))
    # An empty source directory still yields exactly one (empty) chunk.
    empty = source_dir.parent / "empty"
    empty.mkdir()
    manifest = _replicator().create_backup(**_backup_kwargs(empty))
    assert manifest.manifest.chunk_count == 1
    assert manifest.manifest.total_plaintext_bytes == 0
    assert manifest.manifest.files == ()
    # The environment class defaults to whatever the transport declares.
    assert manifest.manifest.dr_environment_class == dr.CLEAN_ROOM

    class _LiveTransport(dr.LocalObjectStoreEmulator):
        environment_class = dr.LIVE_CLOUD

    live = _replicator(transport=_LiveTransport()).create_backup(**_backup_kwargs(source_dir))
    assert live.manifest.dr_environment_class == dr.LIVE_CLOUD


# --------------------------------------------------------------------------- #
# bundle stream
# --------------------------------------------------------------------------- #
def test_bundle_stream_is_canonical_and_round_trips(source_dir: Path) -> None:
    stream, files = dr.bundle_stream(source_dir)
    names = [f.relative_path for f in files]
    assert names == sorted(names)
    assert {f.relative_path for f in files} == {
        "notes.txt",
        "sub/bin.dat",
        next(p.name for p in source_dir.glob("*.sqlite3")),
    }
    for entry in files:
        assert entry.size_bytes == (source_dir / entry.relative_path).stat().st_size
        assert (
            entry.sha256
            == hashlib.sha256((source_dir / entry.relative_path).read_bytes()).hexdigest()
        )
    entries, payloads = dr.parse_bundle_stream(stream)
    assert entries == files
    assert b"".join(payloads) != b""
    assert payloads[0] == (source_dir / entries[0].relative_path).read_bytes()
    assert dr.parse_bundle_stream(b"") == ((), ())
    # Symlinks (files and directories) are never followed into the bundle.
    (source_dir / "link.txt").symlink_to(source_dir / "notes.txt")
    (source_dir / "linked-dir").symlink_to(source_dir / "sub", target_is_directory=True)
    _, files_again = dr.bundle_stream(source_dir)
    assert files_again == files
    (source_dir / "link.txt").unlink()
    (source_dir / "linked-dir").unlink()
    (source_dir / "fifo-skipped").mkdir()
    _, files_with_dir = dr.bundle_stream(source_dir)
    assert files_with_dir == files  # directories are not regular files
    (source_dir / "fifo-skipped").rmdir()
    with pytest.raises(dr.DrReplicationError, match="not a directory"):
        dr.bundle_stream(source_dir / "notes.txt")
    (source_dir.parent / "dir-link").symlink_to(source_dir, target_is_directory=True)
    with pytest.raises(dr.DrReplicationError, match="not a directory"):
        dr.bundle_stream(source_dir.parent / "dir-link")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: b"X" + s[1:],  # magic
        lambda s: s[:5],  # truncated header
        lambda s: s.replace(b"\x00", b"\x01", 1),  # malformed header (one field fewer)
        lambda s: s[:-1],  # truncated payload
        lambda s: s.replace(b"wave 7 dr drill", b"wave 7 DR drill"),  # sha mismatch
    ],
)
def test_parse_bundle_stream_fails_closed(source_dir: Path, mutate: Any) -> None:
    stream, _ = dr.bundle_stream(source_dir)
    with pytest.raises(dr.TamperOrTruncationError):
        dr.parse_bundle_stream(mutate(stream))


# --------------------------------------------------------------------------- #
# replication + clean-room restore drill
# --------------------------------------------------------------------------- #
def test_backup_is_deterministic_and_self_verifying(source_dir: Path) -> None:
    manifest, store, signer, _ = _backup(source=source_dir, chunk_size=700)
    m = manifest.manifest
    assert m.backup_id == BACKUP_ID and m.bucket == BUCKET
    assert m.aead == "AES-256-GCM" and m.kdf == "HKDF-SHA256"
    assert m.dr_environment_class == dr.CLEAN_ROOM
    assert m.transport_class == "LocalObjectStoreEmulator"
    assert m.active_key_id == "kek-1" and m.chunk_size == 700
    assert m.chunk_count == len(m.chunks) == -(-m.total_plaintext_bytes // 700)
    assert [c.index for c in m.chunks] == list(range(m.chunk_count))
    assert {c.key_id for c in m.chunks} == {"kek-1"}
    assert len({c.nonce_hex for c in m.chunks}) == m.chunk_count, "nonces never repeat"
    assert all(len(bytes.fromhex(c.nonce_hex)) == dr.NONCE_BYTES for c in m.chunks)
    assert all(c.plaintext_size == 700 for c in m.chunks[:-1])
    assert all(c.ciphertext_size == c.plaintext_size + 16 for c in m.chunks)
    tree = dr.MerkleAuditTree(tuple(c.canonical_bytes() for c in m.chunks))
    assert m.merkle_root_hex == tree.root_hex()
    assert signer.verify(m.canonical_bytes(), manifest.signature_hex)
    assert manifest.to_dict()["manifest"]["backup_id"] == BACKUP_ID
    keys = store.stored_keys()
    assert f"{BUCKET}/{BACKUP_ID}/manifest.json" in keys
    assert sum(1 for k in keys if "/chunks/" in k) == m.chunk_count
    assert sum(1 for k in keys if "/proofs/" in k) == m.chunk_count
    stored_manifest = dr.SignedDisasterRecoveryManifest.from_dict(
        json.loads(store.get_object(BUCKET, f"{BACKUP_ID}/manifest.json"))
    )
    assert stored_manifest.manifest.canonical_bytes() == m.canonical_bytes()
    assert stored_manifest.signature_hex == manifest.signature_hex
    assert json.loads(manifest.to_json_bytes())["signature_hex"] == manifest.signature_hex
    # The stored (JSON) form carries no leaf hashes; the in-memory one does.
    assert all(c.leaf_hash_hex == dr.leaf_hash(c.canonical_bytes()).hex() for c in m.chunks)
    assert all(c.leaf_hash_hex == "" for c in stored_manifest.manifest.chunks)
    # The stored proof of chunk 0 matches the recomputed tree.
    proof = json.loads(store.get_object(BUCKET, f"{BACKUP_ID}/proofs/proof-000000.json"))
    assert [bytes.fromhex(p) for p in proof] == list(tree.inclusion_proof(0))

    # Determinism: the same nonces, keys and bytes give the same manifest.
    again, _, _, _ = _backup(source=source_dir, chunk_size=700)
    assert again.manifest.canonical_bytes() == m.canonical_bytes()
    assert again.signature_hex == manifest.signature_hex

    # Rotation: a ring whose active key is kek-2 still decrypts kek-1 chunks,
    # while a ring without kek-1 cannot.
    target = source_dir.parent / "restore"
    report = dr.execute_clean_room_restore_drill(
        manifest,
        remote_store=store,
        target_dir=target,
        key_provider=_ring("kek-2", ("kek-1", "kek-2")),
        signer=signer,
        live_event_count=5,
    )
    assert report.passed and report.chunks_aead_verified == m.chunk_count
    with pytest.raises(dr.DrKeyringError):
        dr.execute_clean_room_restore_drill(
            manifest,
            remote_store=store,
            target_dir=source_dir.parent / "restore-2",
            key_provider=_ring("kek-2", ("kek-2",)),
            signer=signer,
            live_event_count=5,
        )


def test_restore_drill_reports_rto_rpo_and_relational_integrity(source_dir: Path) -> None:
    manifest, store, signer, ring = _backup(source=source_dir, chunk_size=512)
    target = source_dir.parent / "restore"
    ticks = iter([5_000, 60_005_000])  # 60 ms of fake wall time
    report = dr.execute_clean_room_restore_drill(
        manifest,
        remote_store=store,
        target_dir=target,
        key_provider=ring,
        signer=signer,
        live_event_count=5,
        clock_ns=lambda: next(ticks),
    )
    assert report.passed and report.rpo_ok and report.rpo_events == 0
    assert report.rto_ms == pytest.approx(60.0)
    assert report.backup_id == BACKUP_ID and report.signature_verified
    assert report.signature_algorithm == "HMAC-SHA256"
    assert report.dr_environment_class == dr.CLEAN_ROOM
    assert report.transport_class == "LocalObjectStoreEmulator"
    assert report.chunk_count == report.chunks_aead_verified == report.merkle_proofs_verified
    assert report.files_restored == len(manifest.manifest.files)
    assert report.bytes_restored == manifest.manifest.total_plaintext_bytes
    assert report.relational_integrity_ok and report.provenance_dag_ok
    assert report.relational_databases_checked == 1 and report.restored_event_count == 5
    assert report.merkle_root_hex == manifest.manifest.merkle_root_hex
    document = report.to_dict()
    assert document["rto_ms"] == 60.0 and document["restored_sha256s"]
    assert document["target_dir"] == str(target)
    for rel, digest in report.restored_sha256s.items():
        assert hashlib.sha256((target / rel).read_bytes()).hexdigest() == digest
    assert (target / "notes.txt").read_text(encoding="utf-8") == "wave 7 dr drill\n"
    assert any(check.startswith("signature=OK") for check in report.checks)
    assert "merkle_root=OK" in report.checks
    assert any("environment_class=CLEAN_ROOM_AEAD_CAS_VERIFIED" in c for c in report.checks)
    assert any("provenance_dag=OK" in c for c in report.checks)
    # A clock that runs backwards never yields a negative RTO.
    backwards = dr.execute_clean_room_restore_drill(
        manifest,
        remote_store=store,
        target_dir=source_dir.parent / "restore-b",
        key_provider=ring,
        signer=signer,
        live_event_count=5,
        clock_ns=lambda: 5,
    )
    assert backwards.rto_ms == 0.0 and backwards.passed

    # The live ledger moved on by two events after the backup: RPO = 2.
    lagging = dr.execute_clean_room_restore_drill(
        manifest,
        remote_store=store,
        target_dir=source_dir.parent / "restore-3",
        key_provider=ring,
        signer=signer,
        live_event_count=7,
    )
    assert lagging.rpo_events == 2 and lagging.rpo_ok is False and lagging.passed is False
    # Without store proofs the tree is still recomputed locally.
    naked = dr.execute_clean_room_restore_drill(
        manifest,
        remote_store=store,
        target_dir=source_dir.parent / "restore-4",
        key_provider=ring,
        signer=signer,
        live_event_count=5,
        proofs_from_store=False,
    )
    assert naked.passed
    # Plain (non-SQLite) bundles restore with zero relational databases checked.
    plain = source_dir.parent / "plain"
    plain.mkdir()
    (plain / "a.txt").write_bytes(b"plain")
    plain_manifest, plain_store, _, _ = _backup(source=plain, chunk_size=64)
    plain_report = dr.execute_clean_room_restore_drill(
        plain_manifest,
        remote_store=plain_store,
        target_dir=source_dir.parent / "restore-plain",
        key_provider=ring,
        signer=signer,
        live_event_count=0,
    )
    assert plain_report.passed and plain_report.relational_databases_checked == 0
    assert plain_report.provenance_dag_ok and plain_report.restored_event_count == 0


def test_restore_drill_refuses_a_non_fresh_target_and_a_bad_signature(source_dir: Path) -> None:
    manifest, store, signer, ring = _backup(source=source_dir)
    target = source_dir.parent / "restore"
    target.mkdir()
    (target / "occupied").write_bytes(b"x")
    with pytest.raises(dr.RestoreTargetError, match="fresh empty directory"):
        dr.execute_clean_room_restore_drill(
            manifest,
            remote_store=store,
            target_dir=target,
            key_provider=ring,
            signer=signer,
            live_event_count=5,
        )
    with pytest.raises(dr.RestoreTargetError):
        dr.execute_clean_room_restore_drill(
            manifest,
            remote_store=store,
            target_dir=source_dir / "notes.txt",
            key_provider=ring,
            signer=signer,
            live_event_count=5,
        )
    fresh = source_dir.parent / "fresh"
    forged = replace(manifest, signature_hex="00" * 32)
    with pytest.raises(dr.ManifestSignatureError, match="does not verify"):
        dr.execute_clean_room_restore_drill(
            forged,
            remote_store=store,
            target_dir=fresh,
            key_provider=ring,
            signer=signer,
            live_event_count=5,
        )
    other_key = dr.HmacManifestSigner(b"another-manifest-key-0123456789")
    with pytest.raises(dr.ManifestSignatureError):
        dr.execute_clean_room_restore_drill(
            manifest,
            remote_store=store,
            target_dir=fresh,
            key_provider=ring,
            signer=other_key,
            live_event_count=5,
        )
    ed25519 = dr.Ed25519ManifestSigner(Ed25519PrivateKey.generate())
    # A signature that verifies under the signer but carries another algorithm
    # label is refused as an algorithm mismatch (never silently accepted).
    mislabeled = replace(manifest, algorithm="Ed25519")
    with pytest.raises(dr.ManifestSignatureError, match="algorithm"):
        dr.execute_clean_room_restore_drill(
            mislabeled,
            remote_store=store,
            target_dir=fresh,
            key_provider=ring,
            signer=signer,
            live_event_count=5,
        )
    assert not fresh.exists(), "a refused drill never creates its target"
    # An Ed25519-signed backup verifies with the holder of the private key ...
    signed_manifest, signed_store, _, _ = _backup(source=source_dir, signer=ed25519, chunk_size=512)
    ok = dr.execute_clean_room_restore_drill(
        signed_manifest,
        remote_store=signed_store,
        target_dir=source_dir.parent / "restore-ed",
        key_provider=ring,
        signer=ed25519,
        live_event_count=5,
    )
    assert ok.passed and ok.signature_algorithm == "Ed25519"
    # ... and with a verifier holding only the public key (not the private one).
    public = serialization.load_pem_public_key(ed25519.public_key_pem())
    assert isinstance(public, Ed25519PublicKey)
    verified = dr.execute_clean_room_restore_drill(
        signed_manifest,
        remote_store=signed_store,
        target_dir=source_dir.parent / "restore-ed2",
        key_provider=ring,
        signer=dr.Ed25519ManifestVerifier(public),
        live_event_count=5,
    )
    assert verified.passed and verified.signature_algorithm == "Ed25519"
    stranger = dr.Ed25519ManifestVerifier(Ed25519PrivateKey.generate().public_key())
    with pytest.raises(dr.ManifestSignatureError, match="does not verify"):
        dr.execute_clean_room_restore_drill(
            signed_manifest,
            remote_store=signed_store,
            target_dir=source_dir.parent / "restore-ed3",
            key_provider=ring,
            signer=stranger,
            live_event_count=5,
        )


@pytest.mark.parametrize(
    "fault",
    [
        dr.DrFault(kind=dr.DrFaultKind.TRUNCATE, key_contains="chunks/chunk-000002"),
        dr.DrFault(kind=dr.DrFaultKind.BIT_FLIP, key_contains="chunks/chunk-000002"),
        dr.DrFault(kind=dr.DrFaultKind.DROP, key_contains="chunks/chunk-000002"),
        dr.DrFault(kind=dr.DrFaultKind.NETWORK_ERROR, key_contains="chunks/chunk-000002"),
    ],
)
def test_restore_drill_fails_closed_on_every_transport_fault(
    source_dir: Path, fault: dr.DrFault
) -> None:
    manifest, store, signer, ring = _backup(source=source_dir, chunk_size=256)
    store.inject_fault(fault)
    with pytest.raises(dr.TamperOrTruncationError) as refused:
        dr.execute_clean_room_restore_drill(
            manifest,
            remote_store=store,
            target_dir=source_dir.parent / "restore",
            key_provider=ring,
            signer=signer,
            live_event_count=5,
        )
    assert str(refused.value).startswith("chunk 2")
    assert store.pending_faults() == ()


def test_restore_drill_detects_tampering_at_every_other_layer(source_dir: Path) -> None:
    manifest, store, signer, ring = _backup(source=source_dir, chunk_size=256)
    m = manifest.manifest
    chunk = m.chunks[1]
    original_ciphertext = store.get_object(BUCKET, chunk.object_key)

    def drill(candidate: dr.SignedDisasterRecoveryManifest, *, where: str = "restore") -> None:
        dr.execute_clean_room_restore_drill(
            candidate,
            remote_store=store,
            target_dir=source_dir.parent / where,
            key_provider=ring,
            signer=signer,
            live_event_count=5,
        )

    # 1. Non-contiguous chunk indices.
    with pytest.raises(dr.TamperOrTruncationError, match="not contiguous"):
        drill(_resign(manifest, signer, chunks=m.chunks[:1] + m.chunks[2:]))
    # 2. A modified chunk record breaks the recomputed Merkle root.
    with pytest.raises(dr.TamperOrTruncationError, match="Merkle root"):
        drill(
            _resign(
                manifest,
                signer,
                chunks=(*m.chunks[:1], replace(chunk, nonce_hex="00" * 12), *m.chunks[2:]),
            )
        )
    # 3. Unsupported AEAD / KDF labels.
    with pytest.raises(dr.TamperOrTruncationError, match="AEAD/KDF"):
        drill(_resign(manifest, signer, aead="AES-128-GCM"))
    # 4. A clean-room restore of a manifest that claims LIVE_CLOUD.
    with pytest.raises(dr.TamperOrTruncationError, match="LIVE_CLOUD_PROVIDER_VERIFIED"):
        drill(_resign(manifest, signer, dr_environment_class=dr.LIVE_CLOUD))
    # 5. A stored proof that disagrees with the recomputed tree.
    proof_key = f"{BACKUP_ID}/proofs/proof-000001.json"
    store.mutate_object(BUCKET, proof_key, lambda payload: b'["' + b"00" * 31 + b'"]')
    with pytest.raises(dr.TamperOrTruncationError, match="stored proof"):
        drill(manifest)
    store.delete_object(BUCKET, proof_key)  # a missing proof is simply not cross-checked
    # 6. Bit-rot on a chunk with the manifest's digest unchanged: SHA-256 first.
    store.mutate_object(
        BUCKET, chunk.object_key, lambda payload: payload[:-1] + bytes([payload[-1] ^ 1])
    )
    with pytest.raises(dr.TamperOrTruncationError, match="ciphertext SHA-256"):
        drill(manifest)
    # 7. ... and with the manifest re-signed over the rotten ciphertext (and
    # the stored proofs removed, since the attacker also recomputed the tree):
    # the AEAD tag is the last line of defence.
    for key in store.list_objects(BUCKET, f"{BACKUP_ID}/proofs/"):
        store.delete_object(BUCKET, key)
    rotten = store.get_object(BUCKET, chunk.object_key)
    with pytest.raises(dr.TamperOrTruncationError, match="AEAD tag"):
        drill(
            _resign_rooted(
                manifest,
                signer,
                chunks=(
                    *m.chunks[:1],
                    replace(chunk, ciphertext_sha256=hashlib.sha256(rotten).hexdigest()),
                    *m.chunks[2:],
                ),
            )
        )
    # 8. A truncated object whose truncation is also reflected in the manifest's
    # size and digest still fails the AEAD tag (the tag is the last authority).
    store.put_object(BUCKET, chunk.object_key, rotten[:-1])
    with pytest.raises(dr.TamperOrTruncationError, match="AEAD tag"):
        drill(
            _resign_rooted(
                manifest,
                signer,
                chunks=(
                    *m.chunks[:1],
                    replace(
                        chunk,
                        ciphertext_size=len(rotten) - 1,
                        ciphertext_sha256=hashlib.sha256(rotten[:-1]).hexdigest(),
                    ),
                    *m.chunks[2:],
                ),
            )
        )
    # 8b. The same truncation *without* the manifest agreeing is a size mismatch.
    with pytest.raises(dr.TamperOrTruncationError, match="truncated"):
        drill(_resign_rooted(manifest, signer, chunks=m.chunks))
    store.put_object(BUCKET, chunk.object_key, original_ciphertext)
    # 9. A nonce that is not 96 bits is refused before decryption.
    with pytest.raises(dr.TamperOrTruncationError, match="96 bits"):
        drill(
            _resign_rooted(
                manifest,
                signer,
                chunks=(*m.chunks[:1], replace(chunk, nonce_hex="abcd"), *m.chunks[2:]),
            )
        )
    # 9b. A chunk whose key id is unknown to the ring fails closed as well.
    with pytest.raises(dr.DrKeyringError, match="not available"):
        drill(
            _resign_rooted(
                manifest,
                signer,
                chunks=(*m.chunks[:1], replace(chunk, key_id="kek-gone"), *m.chunks[2:]),
            ),
            where="restore-unknown-key",
        )
    # 10. The restored ledger's event count disagrees with the manifest.
    with pytest.raises(dr.TamperOrTruncationError, match="events, manifest recorded"):
        drill(_resign(manifest, signer, source_event_count=4))
    # 11. The file table disagrees with the bundle.
    with pytest.raises(dr.TamperOrTruncationError, match="file table"):
        drill(_resign(manifest, signer, files=m.files[:-1]))
    # 12. A dropped chunk object is reported as unavailable, not as empty data.
    store.delete_object(BUCKET, chunk.object_key)
    with pytest.raises(dr.TamperOrTruncationError, match="unavailable"):
        drill(manifest, where="restore-dropped")
    store.put_object(BUCKET, chunk.object_key, original_ciphertext)
    # 13. An unsafe relative path in the bundle is refused on write.
    crafted = _craft_signed_bundle(signer, {"../evil.txt": b"e"})
    record = crafted["manifest"].manifest.chunks[0]
    store.put_object(BUCKET, record.object_key, crafted["ciphertext"])
    with pytest.raises(dr.TamperOrTruncationError, match="unsafe relative path"):
        drill(crafted["manifest"], where="restore-evil")
    assert not (source_dir.parent / "evil.txt").exists()
    assert not (source_dir / "evil.txt").exists()
    assert not (source_dir.parent / "restore-evil").exists(), "refused drill leaves nothing"


def _craft_signed_bundle(
    signer: dr.DRManifestSigner,
    files: dict[str, bytes],
    *,
    backup_id: str = "crafted",
    source_event_count: int = 0,
) -> dict[str, Any]:
    """A one-chunk, correctly sealed backup of arbitrary ``files`` (an attacker
    with the signing key controls every byte of the bundle; only the
    verifier's own checks stand between it and the restore target)."""
    pieces: list[bytes] = []
    entries: list[dr.BundleFileEntry] = []
    for rel in sorted(files):
        payload = files[rel]
        digest = hashlib.sha256(payload).hexdigest()
        pieces.append(
            dr.CHUNK_HEADER_MAGIC
            + rel.encode()
            + b"\x00"
            + str(len(payload)).encode()
            + b"\x00"
            + digest.encode()
            + b"\n"
        )
        pieces.append(payload)
        entries.append(
            dr.BundleFileEntry(relative_path=rel, sha256=digest, size_bytes=len(payload))
        )
    stream = b"".join(pieces)
    key = dr.KeyMaterial(key_id="kek-1", material=KEK_1)
    nonce = bytes(12)
    aad = dr._chunk_aad(backup_id, 0, "kek-1", hashlib.sha256(stream).hexdigest(), len(stream))
    ciphertext = AESGCM(dr._derive_chunk_key(key, backup_id, 0)).encrypt(nonce, stream, aad)
    record = dr.EncryptedChunkRecord(
        index=0,
        object_key=f"{backup_id}/chunks/chunk-000000.bin",
        nonce_hex=nonce.hex(),
        key_id="kek-1",
        plaintext_sha256=hashlib.sha256(stream).hexdigest(),
        plaintext_size=len(stream),
        ciphertext_sha256=hashlib.sha256(ciphertext).hexdigest(),
        ciphertext_size=len(ciphertext),
    )
    tree = dr.MerkleAuditTree((record.canonical_bytes(),))
    manifest = dr.DisasterRecoveryManifest(
        manifest_version=1,
        backup_id=backup_id,
        created_at_ns=1,
        bucket=BUCKET,
        source_label="crafted",
        snapshot_sha256=SNAPSHOT_SHA,
        source_event_count=source_event_count,
        chunk_size=1 << 20,
        total_plaintext_bytes=len(stream),
        aead="AES-256-GCM",
        kdf="HKDF-SHA256",
        active_key_id="kek-1",
        merkle_root_hex=tree.root_hex(),
        dr_environment_class=dr.CLEAN_ROOM,
        transport_class="LocalObjectStoreEmulator",
        files=tuple(entries),
        chunks=(record,),
    )
    signed = dr.SignedDisasterRecoveryManifest(
        manifest=manifest,
        signature_hex=signer.sign(manifest.canonical_bytes()),
        algorithm=signer.algorithm,
    )
    return {"manifest": signed, "ciphertext": ciphertext}


def _sqlite_bytes(build: Any) -> bytes:
    directory = Path(tempfile.mkdtemp(prefix="nexus-sqlite-"))
    path = directory / "db.sqlite3"
    conn = sqlite3.connect(path)
    try:
        build(conn)
        conn.commit()
    finally:
        conn.close()
    data = path.read_bytes()
    shutil.rmtree(directory, ignore_errors=True)
    return data


def test_restore_drill_verifies_the_relational_state_of_restored_databases(
    source_dir: Path,
) -> None:
    manifest, store, signer, ring = _backup(source=source_dir, chunk_size=256)
    store = dr.LocalObjectStoreEmulator(part_size=4096)

    def build_plain(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO t VALUES (1, 'x')")

    def build_dangling_fk(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("CREATE TABLE p (id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE c (id INTEGER PRIMARY KEY, p INTEGER REFERENCES p(id))")
        conn.execute("INSERT INTO c VALUES (1, 99)")  # dangling reference

    def build_broken_dag(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE causal_events (event_id TEXT PRIMARY KEY, depends_on TEXT)")
        conn.execute("INSERT INTO causal_events VALUES ('a', 'missing')")

    def build_parent_child(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE p (id INTEGER PRIMARY KEY, v TEXT)")
        conn.executemany("INSERT INTO p VALUES (?, ?)", [(i, "x" * 200) for i in range(200)])
        conn.execute("CREATE TABLE c (id INTEGER PRIMARY KEY, p INTEGER REFERENCES p(id))")

    # Page-level corruption that ``PRAGMA foreign_key_check`` does not visit
    # (no child rows) but ``PRAGMA integrity_check`` reports.
    intact = bytearray(_sqlite_bytes(build_parent_child))
    intact[4097] = 0x7F  # first freeblock pointer of page 2 -> "free space corruption"
    cases: dict[str, tuple[bytes, str]] = {
        "plain": (_sqlite_bytes(build_plain), "plain.sqlite3"),
        "dangling": (_sqlite_bytes(build_dangling_fk), "dangling.sqlite3"),
        "garbage": (b"this is not a database", "garbage.sqlite3"),
        "dag": (_sqlite_bytes(build_broken_dag), "ledger.sqlite3"),
        "corrupt": (bytes(intact), "corrupt.sqlite3"),
    }
    # 1. A plain database (no causal_events table) passes with zero events.
    crafted = _craft_signed_bundle(signer, {"plain.sqlite3": cases["plain"][0]})
    store.put_object(
        BUCKET, crafted["manifest"].manifest.chunks[0].object_key, crafted["ciphertext"]
    )
    report = dr.execute_clean_room_restore_drill(
        crafted["manifest"],
        remote_store=store,
        target_dir=source_dir.parent / "restore-plain-db",
        key_provider=ring,
        signer=signer,
        live_event_count=0,
    )
    assert report.passed and report.relational_databases_checked == 1
    assert report.restored_event_count == 0 and report.provenance_dag_ok
    # 2. dangling FK, 3. garbage, 4. broken provenance DAG, 5. corrupt pages:
    # all refused, and each refusal leaves no restore directory behind.
    for name, events in (("dangling", 0), ("garbage", 0), ("dag", 1), ("corrupt", 0)):
        crafted = _craft_signed_bundle(
            signer,
            {cases[name][1]: cases[name][0]},
            backup_id=f"crafted-{name}",
            source_event_count=events,
        )
        store.put_object(
            BUCKET, crafted["manifest"].manifest.chunks[0].object_key, crafted["ciphertext"]
        )
        target = source_dir.parent / f"restore-{name}"
        with pytest.raises(dr.TamperOrTruncationError, match="relational state"):
            dr.execute_clean_room_restore_drill(
                crafted["manifest"],
                remote_store=store,
                target_dir=target,
                key_provider=ring,
                signer=signer,
                live_event_count=0,
            )
        assert not target.exists(), "a refused drill leaves nothing behind"
    assert manifest.manifest.backup_id == BACKUP_ID  # the fixture backup is untouched


def test_s3_multipart_etag_rejects_a_non_positive_part_size() -> None:
    with pytest.raises(ValueError, match="part_size"):
        dr.s3_multipart_etag(b"", part_size=0)


def test_bit_flip_on_an_empty_object_is_a_no_op() -> None:
    store = dr.LocalObjectStoreEmulator()
    store.put_object(BUCKET, "empty", b"")
    store.inject_fault(dr.DrFault(kind=dr.DrFaultKind.BIT_FLIP, key_contains="empty"))
    assert store.get_object(BUCKET, "empty") == b""


def test_bundle_header_without_a_terminator_is_truncated() -> None:
    with pytest.raises(dr.TamperOrTruncationError, match="truncated"):
        dr.parse_bundle_stream(dr.CHUNK_HEADER_MAGIC + b"no-terminator")


def test_package_facade_resolves_modules_and_symbols_lazily(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nexus_ai_agent.execution.multihost_fencing_and_dr as pkg
    from nexus_ai_agent.execution.multihost_fencing_and_dr import fenced_lease_consensus as flc

    assert pkg.fenced_lease_consensus is flc
    assert pkg.FencedLeaseLedger is flc.FencedLeaseLedger
    assert pkg.CLEAN_ROOM is dr.CLEAN_ROOM
    assert pkg.execute_clean_room_restore_drill is dr.execute_clean_room_restore_drill
    assert set(pkg.__all__) <= set(dir(pkg))
    assert "__getattr__" in dir(pkg) and "SnapshotLedger" in dir(pkg)
    with pytest.raises(AttributeError, match="no attribute 'not_a_wave7_symbol'"):
        pkg.not_a_wave7_symbol  # noqa: B018
    assert pkg.__getattr__("leaf_hash") is dr.leaf_hash
    # Every advertised name resolves, and a registry-drift entry (a name listed
    # in ``__all__`` that no module owns) fails loudly instead of returning None.
    for name in pkg.__all__:
        assert getattr(pkg, name) is not None, name
    monkeypatch.setattr(pkg, "__all__", (*pkg.__all__, "RegistryDrift"))
    with pytest.raises(AttributeError, match="no attribute 'RegistryDrift'"):
        pkg.__getattr__("RegistryDrift")
