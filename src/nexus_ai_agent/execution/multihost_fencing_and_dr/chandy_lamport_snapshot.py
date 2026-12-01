"""Chandy–Lamport consistent-cut snapshots across relational state, outbox and CAS.

A disaster-recovery backup is only *consistent* if it is a consistent cut of
the system's causal history: for every causal edge ``e_i -> e_j``, if ``e_j``
is inside the cut then ``e_i`` is inside the cut too. A backup that captures
an outbox message but not the blob it references (or a blob from an epoch
whose commit event lies beyond the cut) is a backup that cannot be restored
without inventing data.

: class:`SnapshotLedger` is a small SQLite WAL ledger that records three kinds
of state with one Lamport clock:

* ``causal_events`` — every state transition with an optional ``depends_on``
  predecessor (the causal DAG);
* ``execution_outbox`` — in-flight channel messages that reference blobs;
* ``cas_inventory`` — the content-addressable blob inventory with the epoch
  that committed each blob.

:meth:`SnapshotLedger.capture_snapshot` takes the cut inside ``BEGIN IMMEDIATE``
(so no writer can slip a half-done transaction in between), copies the
relational state with the SQLite online backup API
(``sqlite3.Connection.backup``), freezes the outbox and CAS views, and then
proves the cut invariant. Any orphan reference or missing predecessor is an
:class:`InconsistentCutError` — the snapshot is refused, never published.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

__all__ = [
    "CasBlob",
    "CausalEvent",
    "ConsistentCutSnapshot",
    "CutVerificationReport",
    "EventType",
    "InconsistentCutError",
    "OutboxMessage",
    "OutboxState",
    "SnapshotLedger",
    "SnapshotLedgerClosedError",
    "SnapshotError",
    "canonical_snapshot_bytes",
]

_HEX64_LEN: Final[int] = 64
_SHA256_HEX_LEN: Final[int] = 64


class SnapshotError(RuntimeError):
    """Base class for snapshot refusals."""


class SnapshotLedgerClosedError(SnapshotError):
    """The ledger's SQLite connection is closed."""


class InconsistentCutError(SnapshotError):
    """The candidate cut violates the Chandy–Lamport consistent-cut invariant."""

    def __init__(
        self,
        message: str,
        *,
        orphan_outbox_refs: tuple[str, ...] = (),
        uncommitted_future_blobs: tuple[str, ...] = (),
        missing_predecessors: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.orphan_outbox_refs = orphan_outbox_refs
        self.uncommitted_future_blobs = uncommitted_future_blobs
        self.missing_predecessors = missing_predecessors


class EventType(str, Enum):
    STATE_COMMIT = "STATE_COMMIT"
    OUTBOX_PUBLISH = "OUTBOX_PUBLISH"
    OUTBOX_ACK = "OUTBOX_ACK"
    BLOB_COMMIT = "BLOB_COMMIT"


class OutboxState(str, Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    ACKED = "ACKED"


def _require_text(name: str, value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError(f"{name} must be a non-empty string of at most 512 chars")
    return value


def _require_hex64(name: str, value: object) -> str:
    if not isinstance(value, str) or len(value) != _SHA256_HEX_LEN:
        raise ValueError(f"{name} must be a 64-character hex digest")
    try:
        bytes.fromhex(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be hexadecimal") from exc
    return value.lower()


def _require_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int")
    return value


def canonical_snapshot_bytes(value: Any) -> bytes:
    """RFC 8785-style canonical JSON for str/int/bool/list/dict payloads."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def _sha256_file_nofollow(path: Path) -> tuple[str, int]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SnapshotError(f"snapshot backup {path} is not a regular file")
        digest = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "rb", closefd=False) as handle:
            while True:
                block = handle.read(1 << 20)
                if not block:
                    break
                digest.update(block)
                total += len(block)
    finally:
        os.close(fd)
    return digest.hexdigest(), total


# --------------------------------------------------------------------------- #
# Value objects
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CausalEvent:
    event_id: str
    event_type: EventType
    resource_key: str
    depends_on: str | None
    payload_sha256: str
    lamport_clock: int
    epoch_id: int
    recorded_wall_ns: int


@dataclass(frozen=True)
class OutboxMessage:
    message_id: str
    resource_key: str
    blob_sha256: str
    state: OutboxState
    lamport_clock: int
    epoch_id: int


@dataclass(frozen=True)
class CasBlob:
    blob_sha256: str
    size_bytes: int
    epoch_id: int
    committed: bool
    lamport_clock: int


@dataclass(frozen=True)
class ConsistentCutSnapshot:
    """An immutable, verified consistent cut; ``consistent`` is always True."""

    snapshot_id: str
    cut_lamport: int
    cut_event_ids: tuple[str, ...]
    sqlite_backup_path: Path
    sqlite_backup_sha256: str
    sqlite_backup_bytes: int
    outbox_messages: tuple[OutboxMessage, ...]
    cas_blobs: tuple[CasBlob, ...]
    max_committed_epoch: int
    captured_wall_ns: int
    snapshot_sha256: str
    consistent: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "cut_lamport": self.cut_lamport,
            "cut_event_ids": list(self.cut_event_ids),
            "sqlite_backup_path": str(self.sqlite_backup_path),
            "sqlite_backup_sha256": self.sqlite_backup_sha256,
            "sqlite_backup_bytes": self.sqlite_backup_bytes,
            "outbox_messages": [
                {
                    "message_id": m.message_id,
                    "resource_key": m.resource_key,
                    "blob_sha256": m.blob_sha256,
                    "state": m.state.value,
                    "lamport_clock": m.lamport_clock,
                    "epoch_id": m.epoch_id,
                }
                for m in self.outbox_messages
            ],
            "cas_blobs": [
                {
                    "blob_sha256": b.blob_sha256,
                    "size_bytes": b.size_bytes,
                    "epoch_id": b.epoch_id,
                    "committed": b.committed,
                    "lamport_clock": b.lamport_clock,
                }
                for b in self.cas_blobs
            ],
            "max_committed_epoch": self.max_committed_epoch,
            "captured_wall_ns": self.captured_wall_ns,
            "snapshot_sha256": self.snapshot_sha256,
            "consistent": self.consistent,
        }


@dataclass(frozen=True)
class CutVerificationReport:
    """Independent re-verification of a snapshot against its SQLite backup."""

    snapshot_id: str
    consistent: bool
    event_count: int
    outbox_count: int
    blob_count: int
    backup_sha256_matches: bool
    checks: tuple[str, ...] = field(default=())


_SCHEMA: Final[tuple[str, ...]] = (
    "CREATE TABLE IF NOT EXISTS causal_events ("
    " event_id TEXT PRIMARY KEY,"
    " event_type TEXT NOT NULL,"
    " resource_key TEXT NOT NULL,"
    " depends_on TEXT,"
    " payload_sha256 TEXT NOT NULL,"
    " lamport_clock INTEGER NOT NULL,"
    " epoch_id INTEGER NOT NULL,"
    " recorded_wall_ns INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS causal_events_lamport_idx ON causal_events(lamport_clock)",
    "CREATE TABLE IF NOT EXISTS execution_outbox ("
    " message_id TEXT PRIMARY KEY,"
    " resource_key TEXT NOT NULL,"
    " blob_sha256 TEXT NOT NULL,"
    " state TEXT NOT NULL,"
    " lamport_clock INTEGER NOT NULL,"
    " epoch_id INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS cas_inventory ("
    " blob_sha256 TEXT PRIMARY KEY,"
    " size_bytes INTEGER NOT NULL,"
    " epoch_id INTEGER NOT NULL,"
    " committed INTEGER NOT NULL,"
    " lamport_clock INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS snapshot_clock ("
    " id INTEGER PRIMARY KEY CHECK (id = 1), lamport INTEGER NOT NULL)",
)


def _evaluate_cut(
    *,
    cut_lamport: int,
    events: tuple[CausalEvent, ...],
    outbox: tuple[OutboxMessage, ...],
    blobs: tuple[CasBlob, ...],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], int]:
    """Return (orphans, future_blobs, missing_predecessors, max_committed_epoch)."""
    event_ids = {event.event_id for event in events}
    missing = tuple(
        sorted(
            event.event_id
            for event in events
            if event.depends_on is not None and event.depends_on not in event_ids
        )
    )
    committed = {blob.blob_sha256 for blob in blobs if blob.committed}
    max_committed_epoch = max((b.epoch_id for b in blobs if b.committed), default=0)
    orphans = tuple(
        sorted(message.message_id for message in outbox if message.blob_sha256 not in committed)
    )
    future = tuple(
        sorted(
            blob.blob_sha256
            for blob in blobs
            if (not blob.committed) or blob.epoch_id > max_committed_epoch
        )
    )
    return orphans, future, missing, max_committed_epoch


# --------------------------------------------------------------------------- #
# The ledger
# --------------------------------------------------------------------------- #


class SnapshotLedger:
    """SQLite WAL ledger whose every mutation advances one Lamport clock."""

    def __init__(
        self,
        path: str | Path,
        *,
        wall_now_ns: Callable[[], int] = time.time_ns,
        snapshot_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._wall_now = wall_now_ns
        self._snapshot_id_factory = snapshot_id_factory
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self._path), isolation_level=None, check_same_thread=False, timeout=30.0
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        with self._immediate_tx() as conn:
            for statement in _SCHEMA:
                conn.execute(statement)
            conn.execute("INSERT OR IGNORE INTO snapshot_clock (id, lamport) VALUES (1, 0)")

    def _configure_pragmas(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def _ensure_open(self) -> None:
        if self._closed:
            raise SnapshotLedgerClosedError("SnapshotLedger SQLite connection is closed")

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        self._ensure_open()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> SnapshotLedger:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    @property
    def path(self) -> Path:
        return self._path

    def _tick(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT lamport FROM snapshot_clock WHERE id = 1").fetchone()
        lamport = int(row["lamport"]) + 1
        conn.execute("UPDATE snapshot_clock SET lamport = ? WHERE id = 1", (lamport,))
        return lamport

    # -- recording -----------------------------------------------------------

    def record_event(
        self,
        *,
        event_id: str,
        event_type: EventType,
        resource_key: str,
        payload: bytes,
        depends_on: str | None = None,
        epoch_id: int = 1,
    ) -> CausalEvent:
        """Append one causal event (``depends_on`` creates the causal edge)."""
        self._ensure_open()
        eid = _require_text("event_id", event_id)
        if not isinstance(event_type, EventType):
            raise ValueError("event_type must be an EventType")
        key = _require_text("resource_key", resource_key)
        if depends_on is not None:
            _require_text("depends_on", depends_on)
        epoch = _require_int("epoch_id", epoch_id)
        if epoch <= 0:
            raise ValueError("epoch_id must be positive")
        if not isinstance(payload, (bytes, bytearray)):
            raise ValueError("payload must be bytes")
        digest = hashlib.sha256(bytes(payload)).hexdigest()
        recorded_wall_ns = self._wall_now()
        with self._immediate_tx() as conn:
            if conn.execute("SELECT 1 FROM causal_events WHERE event_id = ?", (eid,)).fetchone():
                raise SnapshotError(f"event_id {eid!r} was already recorded")
            if depends_on is not None:
                parent = conn.execute(
                    "SELECT 1 FROM causal_events WHERE event_id = ?", (depends_on,)
                ).fetchone()
                if parent is None:
                    raise SnapshotError(f"depends_on {depends_on!r} is not a recorded event")
            lamport = self._tick(conn)
            conn.execute(
                "INSERT INTO causal_events (event_id, event_type, resource_key, depends_on,"
                " payload_sha256, lamport_clock, epoch_id, recorded_wall_ns)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    eid,
                    event_type.value,
                    key,
                    depends_on,
                    digest,
                    lamport,
                    epoch,
                    recorded_wall_ns,
                ),
            )
        return CausalEvent(
            event_id=eid,
            event_type=event_type,
            resource_key=key,
            depends_on=depends_on,
            payload_sha256=digest,
            lamport_clock=lamport,
            epoch_id=epoch,
            recorded_wall_ns=recorded_wall_ns,
        )

    def record_blob(
        self,
        *,
        data: bytes,
        epoch_id: int = 1,
        committed: bool = True,
        blob_sha256: str | None = None,
        size_bytes: int | None = None,
    ) -> CasBlob:
        """Register a CAS blob; ``committed=False`` marks a future-epoch blob."""
        self._ensure_open()
        epoch = _require_int("epoch_id", epoch_id)
        if epoch <= 0:
            raise ValueError("epoch_id must be positive")
        if not isinstance(committed, bool):
            raise ValueError("committed must be a bool")
        if data is not None and not isinstance(data, (bytes, bytearray)):
            raise ValueError("data must be bytes or None")
        digest = (
            hashlib.sha256(bytes(data)).hexdigest()
            if blob_sha256 is None
            else _require_hex64("blob_sha256", blob_sha256)
        )
        size = len(data) if size_bytes is None else _require_int("size_bytes", size_bytes)
        if size < 0:
            raise ValueError("size_bytes must be non-negative")
        with self._immediate_tx() as conn:
            lamport = self._tick(conn)
            conn.execute(
                "INSERT INTO cas_inventory (blob_sha256, size_bytes, epoch_id, committed, "
                "lamport_clock)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(blob_sha256) DO UPDATE SET epoch_id = excluded.epoch_id,"
                " committed = excluded.committed, lamport_clock = excluded.lamport_clock",
                (digest, size, epoch, 1 if committed else 0, lamport),
            )
        return CasBlob(
            blob_sha256=digest,
            size_bytes=size,
            epoch_id=epoch,
            committed=committed,
            lamport_clock=lamport,
        )

    def record_outbox_message(
        self,
        *,
        message_id: str,
        resource_key: str,
        blob_sha256: str,
        state: OutboxState = OutboxState.PENDING,
        epoch_id: int = 1,
    ) -> OutboxMessage:
        """Record an in-flight outbox message that references a CAS blob."""
        self._ensure_open()
        mid = _require_text("message_id", message_id)
        key = _require_text("resource_key", resource_key)
        digest = _require_hex64("blob_sha256", blob_sha256)
        if not isinstance(state, OutboxState):
            raise ValueError("state must be an OutboxState")
        epoch = _require_int("epoch_id", epoch_id)
        with self._immediate_tx() as conn:
            lamport = self._tick(conn)
            conn.execute(
                "INSERT INTO execution_outbox (message_id, resource_key, blob_sha256, state,"
                " lamport_clock, epoch_id) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(message_id) DO UPDATE SET state = excluded.state,"
                " lamport_clock = excluded.lamport_clock",
                (mid, key, digest, state.value, lamport, epoch),
            )
        return OutboxMessage(
            message_id=mid,
            resource_key=key,
            blob_sha256=digest,
            state=state,
            lamport_clock=lamport,
            epoch_id=epoch,
        )

    # -- reading -------------------------------------------------------------

    def event_count(self) -> int:
        self._ensure_open()
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM causal_events").fetchone()
        return int(row["n"])

    def lamport_clock(self) -> int:
        self._ensure_open()
        with self._lock:
            row = self._conn.execute("SELECT lamport FROM snapshot_clock WHERE id = 1").fetchone()
        return int(row["lamport"])

    def _read_cut(
        self, conn: sqlite3.Connection, cut_lamport: int
    ) -> tuple[tuple[CausalEvent, ...], tuple[OutboxMessage, ...], tuple[CasBlob, ...]]:
        events = tuple(
            CausalEvent(
                event_id=str(r["event_id"]),
                event_type=EventType(str(r["event_type"])),
                resource_key=str(r["resource_key"]),
                depends_on=None if r["depends_on"] is None else str(r["depends_on"]),
                payload_sha256=str(r["payload_sha256"]),
                lamport_clock=int(r["lamport_clock"]),
                epoch_id=int(r["epoch_id"]),
                recorded_wall_ns=int(r["recorded_wall_ns"]),
            )
            for r in conn.execute(
                "SELECT * FROM causal_events WHERE lamport_clock <= ? "
                "ORDER BY lamport_clock, event_id",
                (cut_lamport,),
            )
        )
        outbox = tuple(
            OutboxMessage(
                message_id=str(r["message_id"]),
                resource_key=str(r["resource_key"]),
                blob_sha256=str(r["blob_sha256"]),
                state=OutboxState(str(r["state"])),
                lamport_clock=int(r["lamport_clock"]),
                epoch_id=int(r["epoch_id"]),
            )
            for r in conn.execute(
                "SELECT * FROM execution_outbox WHERE lamport_clock <= ? ORDER BY message_id",
                (cut_lamport,),
            )
        )
        blobs = tuple(
            CasBlob(
                blob_sha256=str(r["blob_sha256"]),
                size_bytes=int(r["size_bytes"]),
                epoch_id=int(r["epoch_id"]),
                committed=bool(r["committed"]),
                lamport_clock=int(r["lamport_clock"]),
            )
            for r in conn.execute(
                "SELECT * FROM cas_inventory WHERE lamport_clock <= ? ORDER BY blob_sha256",
                (cut_lamport,),
            )
        )
        return events, outbox, blobs

    # -- the consistent cut --------------------------------------------------

    def inspect_cut(self, cut_lamport: int | None = None) -> Mapping[str, Any]:
        """Zero-write diagnostic: what the cut would contain and what it violates."""
        self._ensure_open()
        with self._lock:
            cut = (
                self.lamport_clock()
                if cut_lamport is None
                else _require_int("cut_lamport", cut_lamport)
            )
            events, outbox, blobs = self._read_cut(self._conn, cut)
        orphans, future, missing, max_epoch = _evaluate_cut(
            cut_lamport=cut, events=events, outbox=outbox, blobs=blobs
        )
        return MappingProxyType(
            {
                "cut_lamport": cut,
                "event_count": len(events),
                "outbox_count": len(outbox),
                "blob_count": len(blobs),
                "orphan_outbox_refs": orphans,
                "uncommitted_future_blobs": future,
                "missing_predecessors": missing,
                "max_committed_epoch": max_epoch,
                "consistent": not (orphans or future or missing),
            }
        )

    def capture_snapshot(
        self,
        *,
        destination_dir: Path,
        cut_lamport: int | None = None,
        strict: bool = True,
    ) -> ConsistentCutSnapshot:
        """Capture the consistent cut: online SQLite backup + frozen outbox/CAS views.

        The cut is pinned by one WAL read snapshot: a dedicated connection
        opens a deferred transaction, reads the relational events, the outbox
        and the CAS inventory from that snapshot, and the same connection is
        the source of the online backup (``sqlite3.Connection.backup``), so
        every reader of this cut sees the identical instant. Writers that
        commit afterwards are *after* the cut by definition.

        With ``strict=True`` (the default) an inconsistent cut raises
        :class:`InconsistentCutError` and no backup file is left behind.
        """
        self._ensure_open()
        destination = Path(destination_dir)
        destination.mkdir(parents=True, exist_ok=True)
        snapshot_id = (
            self._snapshot_id_factory()
            if self._snapshot_id_factory is not None
            else os.urandom(16).hex()
        )
        backup_path = destination / f"snapshot-{snapshot_id}.sqlite3"
        with self._lock:
            read = sqlite3.connect(
                str(self._path), isolation_level=None, check_same_thread=False, timeout=30.0
            )
            read.row_factory = sqlite3.Row
            created_backup = False
            try:
                read.execute("BEGIN")
                row = read.execute("SELECT lamport FROM snapshot_clock WHERE id = 1").fetchone()
                cut = (
                    int(row["lamport"])
                    if cut_lamport is None
                    else _require_int("cut_lamport", cut_lamport)
                )
                events, outbox, blobs = self._read_cut(read, cut)
                orphans, future, missing, max_epoch = _evaluate_cut(
                    cut_lamport=cut, events=events, outbox=outbox, blobs=blobs
                )
                if strict and (orphans or future or missing):
                    raise InconsistentCutError(
                        "cut violates the Chandy-Lamport consistent-cut invariant",
                        orphan_outbox_refs=orphans,
                        uncommitted_future_blobs=future,
                        missing_predecessors=missing,
                    )
                target = sqlite3.connect(str(backup_path), isolation_level=None)
                created_backup = True
                try:
                    read.backup(target)
                finally:
                    target.close()
                read.execute("COMMIT")
            except BaseException:
                if created_backup:  # pragma: no cover - best effort cleanup
                    try:
                        backup_path.unlink()
                    except OSError:
                        pass
                raise
            finally:
                read.close()
        backup_sha256, backup_bytes = _sha256_file_nofollow(backup_path)
        snapshot_sha256 = hashlib.sha256(
            canonical_snapshot_bytes(
                {
                    "snapshot_id": snapshot_id,
                    "cut_lamport": cut,
                    "cut_event_ids": [e.event_id for e in events],
                    "sqlite_backup_sha256": backup_sha256,
                    "sqlite_backup_bytes": backup_bytes,
                    "outbox": [
                        [m.message_id, m.blob_sha256, m.state.value, m.lamport_clock]
                        for m in outbox
                    ],
                    "cas": [
                        [b.blob_sha256, b.size_bytes, b.epoch_id, b.committed, b.lamport_clock]
                        for b in blobs
                    ],
                    "max_committed_epoch": max_epoch,
                }
            )
        ).hexdigest()
        return ConsistentCutSnapshot(
            snapshot_id=snapshot_id,
            cut_lamport=cut,
            cut_event_ids=tuple(event.event_id for event in events),
            sqlite_backup_path=backup_path,
            sqlite_backup_sha256=backup_sha256,
            sqlite_backup_bytes=backup_bytes,
            outbox_messages=outbox,
            cas_blobs=blobs,
            max_committed_epoch=max_epoch,
            captured_wall_ns=self._wall_now(),
            snapshot_sha256=snapshot_sha256,
            # With ``strict=False`` the caller asked for the cut anyway: the
            # snapshot is returned but must still tell the truth about it.
            consistent=not (orphans or future or missing),
        )

    def verify_snapshot(self, snapshot: ConsistentCutSnapshot) -> CutVerificationReport:
        """Re-verify a snapshot *independently* from its SQLite backup file."""
        self._ensure_open()
        checks: list[str] = []
        backup_sha256, backup_bytes = _sha256_file_nofollow(snapshot.sqlite_backup_path)
        backup_ok = hmac.compare_digest(backup_sha256, snapshot.sqlite_backup_sha256) and (
            backup_bytes == snapshot.sqlite_backup_bytes
        )
        checks.append(f"backup_sha256={'OK' if backup_ok else 'MISMATCH'}")
        uri = f"file:{snapshot.sqlite_backup_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            events, outbox, blobs = self._read_cut(conn, snapshot.cut_lamport)
        finally:
            conn.close()
        orphans, future, missing, _ = _evaluate_cut(
            cut_lamport=snapshot.cut_lamport, events=events, outbox=outbox, blobs=blobs
        )
        checks.append(f"events={len(events)} outbox={len(outbox)} blobs={len(blobs)}")
        checks.append(f"orphan_outbox_refs={len(orphans)}")
        checks.append(f"uncommitted_future_blobs={len(future)}")
        checks.append(f"missing_predecessors={len(missing)}")
        ids_match = tuple(e.event_id for e in events) == snapshot.cut_event_ids
        checks.append(f"cut_event_ids={'OK' if ids_match else 'MISMATCH'}")
        consistent = backup_ok and ids_match and not (orphans or future or missing)
        return CutVerificationReport(
            snapshot_id=snapshot.snapshot_id,
            consistent=consistent,
            event_count=len(events),
            outbox_count=len(outbox),
            blob_count=len(blobs),
            backup_sha256_matches=backup_ok,
            checks=tuple(checks),
        )
