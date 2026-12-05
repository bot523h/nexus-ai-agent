"""KY-1: signing-key material lives only in the keyring file, never in the DB.

Defect **KY-1** (remediation v3.13.0).  On unmodified main the engine wrote
``key_hex`` — the raw 64-hex signing key — into the ``media_slice_keyring``
table, so a copy of ``slice.db`` (or of its ``-wal``) was a copy of the signing
key.  The keyring *file* was 0600; the database, its ``-wal`` and its ``-shm``
were created with the process umask, and the database's own directory was not
narrowed at all.

The contract proved here, on real files and real SQLite:

* the database stores only ``key_id`` and a 64-hex
  ``HMAC-SHA256(key, b"nexus-media-slice-key-id-v1")`` fingerprint;
* a raw byte scan of the database, ``-wal`` and ``-shm`` finds no key hex and no
  key bytes — after creation, after a real sealed passport, and after a legacy
  database is migrated;
* the database, ``-wal``, ``-shm`` and the keyring file are exactly ``0600`` and
  the directory is exactly ``0700``;
* a legacy database (built with the old schema and a plaintext row) migrates,
  keeps verifying the passport the old process sealed, and loses the plaintext
  from the table *and* from the write-ahead log;
* a missing keyring file next to a database that holds a fingerprint fails
  closed with the fixed ``MEDIA_SLICE_KEYRING_MISSING`` code.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from nexus_ai_agent.creative.real_media_vertical_slice import (
    vertical_slice_orchestrator as orch_mod,
)
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
    encode_media_container,
)
from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
    MediaSliceConfigurationError,
    RealMediaVerticalSliceOrchestrator,
    SliceActor,
    VerticalSliceRequest,
)

FRAME_RATE = Fraction(24, 1)
SAMPLE_RATE = 48000
OPS = ("portrait.retouch_skin", "color.white_balance")
LEGACY_SCHEMA = """
CREATE TABLE IF NOT EXISTS media_slice_actors (
    actor_id TEXT PRIMARY KEY, role TEXT NOT NULL, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_slice_claims (
    project_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
    request_sha256 TEXT NOT NULL, status TEXT NOT NULL, cas_path TEXT,
    cas_sha256 TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS media_slice_passports (
    project_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, sequence INTEGER NOT NULL,
    passport_json TEXT NOT NULL, passport_sha256 TEXT NOT NULL,
    prev_passport_sha256 TEXT NOT NULL, cas_path TEXT NOT NULL,
    cas_sha256 TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS media_slice_keyring (
    id INTEGER PRIMARY KEY CHECK (id = 1), key_hex TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_slice_decisions (
    project_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, decision TEXT NOT NULL,
    actor_id TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, idempotency_key)
);
"""


def _frames() -> np.ndarray:
    rng = np.random.default_rng(20261205)
    ys = np.linspace(0.0, 1.0, 32)[:, None]
    base = np.stack([0.3 + 0.1 * (1 - ys), 0.5 + 0.1 * (1 - ys), 0.85 + 0.1 * (1 - ys)], -1)
    base = np.repeat(base, 48, axis=1) + 0.03 * rng.standard_normal((32, 48, 3))
    frames = np.zeros((6, 32, 48, 3), dtype=np.uint8)
    for index in range(6):
        frames[index] = np.clip(base * 255.0 + 5.0 * index, 0, 255).astype(np.uint8)
    return frames


def _audio() -> np.ndarray:
    time = np.arange(int(SAMPLE_RATE * 0.5)) / SAMPLE_RATE
    return np.stack([0.2 * np.sin(2 * np.pi * 440 * time), 0.2 * np.cos(2 * np.pi * 660 * time)], 1)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    assert tmp_path.exists()
    yield


@pytest.fixture
def media(tmp_path: Path) -> Path:
    path = tmp_path / "clip.avi"
    encode_media_container(
        path,
        _frames(),
        frame_rate=FRAME_RATE,
        audio_pcm=_audio(),
        audio_sample_rate=48000,
    )
    return path


def _request(source: Path) -> VerticalSliceRequest:
    return VerticalSliceRequest(
        project_id="proj-a",
        idempotency_key="ky1-k1",
        source_path=str(source),
        source_in=Fraction(0, 1),
        source_out=Fraction(6, 24),
        frame_rate=FRAME_RATE,
        operations=OPS,
    )


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _raw_bytes(db_path: Path) -> bytes:
    blobs = b""
    for name in (db_path.name, db_path.name + "-wal", db_path.name + "-shm"):
        sibling = db_path.with_name(name)
        if sibling.exists():
            blobs += sibling.read_bytes()
    return blobs


def _key_bytes(db_path: Path) -> bytes:
    keyfile = db_path.with_name(db_path.name + ".keyring")
    return bytes.fromhex(keyfile.read_text(encoding="utf-8").strip())


def test_the_database_never_contains_key_material(tmp_path: Path, media: Path) -> None:
    db_path = tmp_path / "slice.db"
    engine = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    try:
        engine.register_actor("renderer-1", "studio_admin")
        key = _key_bytes(db_path)
        raw = _raw_bytes(db_path)
        assert key.hex().encode("ascii") not in raw
        assert key not in raw
        result = engine.execute_vertical_slice(_request(media), SliceActor("renderer-1"))
        assert result.passport.signature_hex
        raw = _raw_bytes(db_path)
        assert key.hex().encode("ascii") not in raw, "the key hex is in the database"
        assert key not in raw, "the key bytes are in the database"
        assert engine.verify_full_media_passport("proj-a", "ky1-k1").valid is True
    finally:
        engine.close()


def test_every_durable_file_and_directory_is_owner_only(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    db_path = root / "slice.db"
    engine = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    try:
        engine.register_actor("renderer-1", "studio_admin")
        assert _mode(root) == 0o700, oct(_mode(root))
        assert _mode(db_path) == 0o600
        assert _mode(root / "slice.db.keyring") == 0o600
        for name in ("slice.db-wal", "slice.db-shm"):
            sibling = root / name
            if sibling.exists():
                assert _mode(sibling) == 0o600, (name, oct(_mode(sibling)))
    finally:
        engine.close()


def test_the_stored_fingerprint_is_the_documented_hmac(tmp_path: Path) -> None:
    import hashlib
    import hmac

    db_path = tmp_path / "slice.db"
    engine = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    try:
        key = _key_bytes(db_path)
        expected = hmac.new(key, orch_mod.KEY_FINGERPRINT_LABEL, hashlib.sha256).hexdigest()
        connection = sqlite3.connect(db_path)
        try:
            row = connection.execute(
                "SELECT key_id, fingerprint_hex FROM media_slice_keyring WHERE id = 1"
            ).fetchone()
        finally:
            connection.close()
        assert row is not None
        assert row[1] == expected
        assert row[0] == expected[:16]
    finally:
        engine.close()


def test_a_legacy_database_migrates_and_still_verifies_its_old_passport(
    tmp_path: Path, media: Path
) -> None:
    """The passport sealed by the *old* engine must verify after the migration."""
    db_path = tmp_path / "legacy.db"
    cas_dir = tmp_path / "cas"
    engine = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=cas_dir)
    try:
        engine.register_actor("renderer-1", "studio_admin")
        sealed = engine.execute_vertical_slice(_request(media), SliceActor("renderer-1"))
        key = _key_bytes(db_path)
    finally:
        engine.close()

    # Rebuild the same database with the pre-KY-1 schema and a plaintext row.
    connection = sqlite3.connect(db_path, isolation_level=None)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DROP TABLE media_slice_keyring")
        connection.execute(
            "CREATE TABLE media_slice_keyring (id INTEGER PRIMARY KEY CHECK (id = 1), "
            "key_hex TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO media_slice_keyring (id, key_hex, created_at) VALUES (1, ?, 'now')",
            (key.hex(),),
        )
        connection.execute("COMMIT")
    finally:
        connection.close()
    assert key.hex().encode() in _raw_bytes(db_path), "fixture did not embed the plaintext"

    migrated = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=cas_dir)
    try:
        raw = _raw_bytes(db_path)
        assert key.hex().encode("ascii") not in raw, "plaintext survived the migration"
        assert key not in raw
        connection = sqlite3.connect(db_path)
        try:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(media_slice_keyring)")
            }
        finally:
            connection.close()
        assert "key_hex" not in columns
        assert _key_bytes(db_path) == key, "the migration must not rotate the key"
        audit = migrated.verify_full_media_passport("proj-a", "ky1-k1")
        assert audit.valid is True, audit.reasons
        assert audit.passport is not None
        assert audit.passport.signature_hex == sealed.passport.signature_hex
    finally:
        migrated.close()


def test_a_missing_keyring_file_next_to_a_fingerprinted_database_fails_closed(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "slice.db"
    engine = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    engine.close()
    keyfile = db_path.with_name(db_path.name + ".keyring")
    assert keyfile.exists()
    keyfile.unlink()
    with pytest.raises(MediaSliceConfigurationError) as caught:
        RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    assert orch_mod.KEYRING_MISSING_CODE in str(caught.value)


def test_a_rotated_keyring_file_is_refused(tmp_path: Path) -> None:
    db_path = tmp_path / "slice.db"
    engine = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    engine.close()
    keyfile = db_path.with_name("slice.db.keyring")
    keyfile.write_text("00" * 32, encoding="utf-8")
    with pytest.raises(MediaSliceConfigurationError):
        RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")


def test_the_wal_pragmas_are_unchanged(tmp_path: Path) -> None:
    db_path = tmp_path / "slice.db"
    engine = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    try:
        # ``foreign_keys`` and ``busy_timeout`` are per-connection settings, so they
        # are asserted on the engine's own connection — a fresh ``sqlite3.connect``
        # would report the defaults and prove nothing about the engine.
        connection = engine._connection()
        try:
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        finally:
            connection.close()
    finally:
        engine.close()
