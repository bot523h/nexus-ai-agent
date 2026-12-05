"""G6 / KY-1: signing keys live only in the keyring file.

The defect: on ``main`` every oracle wrote the key's hex into
``media_slice_keyring.key_hex`` *and* into the keyring file, so the plaintext key
sat inside the database, its ``-wal`` and its ``-shm``, which were created with
the default umask (``0644``).  Anyone who could read a backup, a copy or a
volume snapshot of the ledger could sign a passport.

These tests read the raw bytes of all three database files after real activity
and assert the key does not appear, check the exact file modes, and drive the
legacy-schema migration end to end.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
import stat
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path

import pytest

from nexus_ai_agent.creative.real_media_vertical_slice import (
    portrait_scene_omega_executor as omega,
)
from nexus_ai_agent.creative.real_media_vertical_slice import (
    vertical_slice_orchestrator as orch_mod,
)
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
    MediaSliceConfigurationError,
)

RealMediaVerticalSliceOrchestrator = orch_mod.RealMediaVerticalSliceOrchestrator
SliceActor = orch_mod.SliceActor
VerticalSliceRequest = orch_mod.VerticalSliceRequest

KEYS = ("NEXUS_MEDIA_SLICE_SIGNING_KEY", "NEXUS_ENV")

#: Legacy schema, exactly as ``main`` created it before this round.
LEGACY_KEYRING_SCHEMA = """
CREATE TABLE media_slice_keyring (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    key_hex TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    yield


def _modes(db_path: Path) -> dict[str, int]:
    found: dict[str, int] = {}
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            found[suffix or "main"] = stat.S_IMODE(os.stat(candidate).st_mode)
    return found


def _scan(db_path: Path, needle: bytes) -> dict[str, bool]:
    found: dict[str, bool] = {}
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            found[suffix or "main"] = needle in candidate.read_bytes()
    return found


def _fingerprint(key: bytes) -> str:
    return hmac.new(key, b"nexus-media-slice-key-id-v1", hashlib.sha256).hexdigest()


def test_the_key_never_appears_in_the_database_bytes(
    tmp_path: Path,
) -> None:
    """After create *and* real activity, no db/-wal/-shm byte holds the key."""
    db_path = tmp_path / "slice.db"
    orchestrator = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    key = orchestrator._signing_key
    orchestrator.register_actor("renderer-1", "studio_admin")
    # Real writes, so the -wal actually carries committed frames.
    for index in range(5):
        with orchestrator._transaction() as connection:
            connection.execute(
                "INSERT INTO media_slice_claims "
                "(project_id, idempotency_key, request_sha256, status, cas_path, cas_sha256,"
                " created_at, updated_at) VALUES (?, ?, ?, 'IN_PROGRESS', '', '', ?, ?)",
                ("proj-a", f"k{index}", "a" * 64, "t", "t"),
            )
    orchestrator.close()
    assert _scan(db_path, key.hex().encode()) == {} or not any(
        _scan(db_path, key.hex().encode()).values()
    )
    assert _scan(db_path, key.hex().upper().encode()).get("main", False) is False
    assert not any(_scan(db_path, key.hex().encode()).values())


def test_the_file_modes_are_exactly_0600_and_0700(tmp_path: Path) -> None:
    """The database, its WAL and SHM sides, and the keyring are all owner-only."""
    db_path = tmp_path / "private" / "slice.db"
    orchestrator = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    orchestrator.register_actor("renderer-1", "studio_admin")
    orchestrator.close()
    modes = _modes(db_path)
    assert modes["main"] == 0o600, modes
    for name, mode in modes.items():
        assert mode == 0o600, (name, mode)
    keyring = db_path.with_name(db_path.name + ".keyring")
    assert stat.S_IMODE(os.stat(keyring).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(keyring.parent).st_mode) == 0o700


def test_the_recorded_identity_is_the_fingerprint_not_the_key(tmp_path: Path) -> None:
    db_path = tmp_path / "slice.db"
    orchestrator = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    key = orchestrator._signing_key
    orchestrator.close()
    connection = sqlite3.connect(db_path)
    try:
        columns = [
            row[1] for row in connection.execute("PRAGMA table_info(media_slice_keyring_v2)")
        ]
        row = connection.execute(
            "SELECT key_id, fingerprint FROM media_slice_keyring_v2"
        ).fetchone()
    finally:
        connection.close()
    assert "key_hex" not in columns
    assert row is not None
    assert row[0] == orch_mod.MEDIA_SLICE_KEY_ID
    assert row[1] == _fingerprint(key)
    assert row[1] != key.hex()


def test_a_legacy_database_is_migrated_and_its_plaintext_scrubbed(tmp_path: Path) -> None:
    """A database built by the old schema migrates; the key hex is gone afterwards."""
    db_path = tmp_path / "legacy.db"
    legacy_key = bytes.fromhex("cd" * 32)
    connection = sqlite3.connect(db_path)
    try:
        for statement in orch_mod._SCHEMA:
            if "media_slice_keyring_v2" in statement:
                continue
            connection.execute(statement)
        connection.execute(LEGACY_KEYRING_SCHEMA)
        connection.execute(
            "INSERT INTO media_slice_keyring (id, key_hex, created_at) VALUES (1, ?, 't')",
            (legacy_key.hex(),),
        )
        connection.commit()
    finally:
        connection.close()
    assert legacy_key.hex().encode() in db_path.read_bytes()

    orchestrator = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    assert orchestrator._signing_key == legacy_key
    orchestrator.close()

    connection = sqlite3.connect(db_path)
    try:
        legacy = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'media_slice_keyring'"
        ).fetchone()
        row = connection.execute(
            "SELECT fingerprint FROM media_slice_keyring_v2 WHERE id = 1"
        ).fetchone()
    finally:
        connection.close()
    assert legacy is None
    assert row is not None and row[0] == _fingerprint(legacy_key)
    # The scrub must have removed the plaintext from every page that is visible.
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            assert legacy_key.hex().encode() not in candidate.read_bytes()
    # And the key survives in the keyring file, so old passports still verify.
    keyring = db_path.with_name(db_path.name + ".keyring")
    assert bytes.fromhex(keyring.read_text().strip()) == legacy_key


def test_a_missing_keyring_with_an_existing_ledger_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Losing the keyring must be an error, not a silent re-key of the ledger."""
    db_path = tmp_path / "slice.db"
    first = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    keyfile = db_path.with_name(db_path.name + ".keyring")
    first.close()
    keyfile.unlink()
    monkeypatch.setenv("NEXUS_ENV", "production")
    with pytest.raises(MediaSliceConfigurationError):
        RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")


def test_a_swapped_keyring_is_refused(tmp_path: Path) -> None:
    """A keyring whose key does not match the recorded fingerprint is a hard error."""
    db_path = tmp_path / "slice.db"
    first = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    first.close()
    keyfile = db_path.with_name(db_path.name + ".keyring")
    keyfile.chmod(0o600)
    keyfile.write_text("ef" * 32)
    with pytest.raises(MediaSliceConfigurationError):
        RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")


def test_a_configured_key_that_disagrees_with_the_fingerprint_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "slice.db"
    first = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    first.close()
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", "ab" * 32)
    with pytest.raises(MediaSliceConfigurationError):
        RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")


def test_passports_sealed_before_a_restart_still_verify(tmp_path: Path, input_media: Path) -> None:
    """A restart re-reads the same key from the keyring, so the seal still verifies.

    This is the property the whole change is judged on: moving the key out of the
    database must not invalidate a passport that was already sealed.
    """
    db_path = tmp_path / "slice.db"
    cas = tmp_path / "cas"
    request = VerticalSliceRequest(
        project_id="proj-a",
        idempotency_key="ky-1",
        source_path=str(input_media),
        source_in=Fraction(0, 1),
        source_out=Fraction(6, 24),
        frame_rate=Fraction(24, 1),
        operations=(omega.COLOR_OPERATIONS[1],),
    )
    first = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=cas)
    first.register_actor("renderer-1", "studio_admin")
    try:
        sealed = first.execute_vertical_slice(
            request, SliceActor(actor_id="renderer-1", role="studio_admin")
        )
    finally:
        first.close()
    key_before = first._signing_key
    second = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=cas)
    try:
        assert second._signing_key == key_before
        audit = second.verify_full_media_passport("proj-a", "ky-1")
        assert audit.valid is True, audit.reasons
        assert audit.passport is not None
        assert audit.passport.sha256() == sealed.passport.sha256()
    finally:
        second.close()


def test_the_orchestrator_declares_its_key_identity() -> None:
    assert orch_mod.MEDIA_SLICE_KEY_ID == "media-slice-key-1"
    key = bytes.fromhex("11" * 32)
    digest = orch_mod.media_slice_key_fingerprint(key)
    assert len(digest) == 64
    assert digest == _fingerprint(key)
    with pytest.raises(MediaSliceConfigurationError):
        orch_mod.media_slice_key_fingerprint(b"short")
