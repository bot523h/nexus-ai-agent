"""Execution-queue reliability closures: schema, fencing, heartbeat, publication.

Six closed audit findings live here, each one a *provable* property rather than a
comment:

``task-259`` — :class:`InFlightSchemaInvariantStore`
    The in-flight invariant ("a claimed job has an attempt id, an epoch >= 1, a
    worker id and a positive start instant") is enforced by the **database
    schema** (``CHECK`` constraints), translated into a typed
    :class:`InFlightSchemaViolationError`.  A code path that forgets to set the
    provenance of a claim cannot write the row at all.

``task-263`` — :class:`SingleOwnerQueueStartupGuard`
    Single-owner authority is an OS-level exclusive ``flock`` on a lock file
    opened ``O_NOFOLLOW`` plus a durable lease row written under
    ``BEGIN IMMEDIATE``.  A second process (or a second runtime instance in the
    same process) fails closed with :class:`SingleOwnerStartupConflictError`
    instead of silently double-owning the queue.

``task-256`` — :class:`QueueHeartbeatLivenessMonitor`
    The takeover bug: a *slow but perfectly healthy* worker was taken over
    because the job exceeded its nominal duration.  Liveness is now decided by
    the durable heartbeat, never by wall-clock duration:

    * **Rule A** a live heartbeat means the worker owns the job, however long it
      runs (:class:`LiveWorkerTakeoverForbiddenError`);
    * **Rule B** a missing heartbeat or an ``UNKNOWN_UPGRADE`` / ``EXPIRED``
      state is *not* proof of death, so automatic takeover is refused
      (:class:`AmbiguousHeartbeatTakeoverError`);
    * **Rule C** takeover is permitted only for an ``ACTIVE`` heartbeat older
      than the timeout, and it increments ``attempt_epoch`` inside
      ``BEGIN IMMEDIATE`` so the old attempt is permanently fenced.

``task-255`` — :class:`AttemptScopedRenderPublisher`
    Attempt scoping reaches the very last step: a candidate is written inside
    ``<staging_root>/<job_id>/<attempt_id>_epoch_<n>/`` with ``O_NOFOLLOW`` and
    ``fsync``, and published with ``os.replace`` only after the queue row —
    read under ``BEGIN IMMEDIATE`` — still names this exact
    ``(attempt_id, attempt_epoch)``, the job is still ``IN_FLIGHT`` and no
    cancellation was requested.  A superseded attempt can never touch the final
    path (:class:`StaleAttemptPublishError`).

``task-262`` — :class:`QuarantineRetentionGovernor`
    Quarantine retention is bounded and deterministic (oldest first, ties by
    id), and a ``forensic_hold`` entry is never evicted, no matter the bound.

``task-261`` — :class:`QueueCancellationBoundaryCoordinator`
    The request queue and the execution queue have *different* cancellation
    contracts, and both are explicit: pre-dispatch cancellation flips the row to
    ``CANCELLED_PRE_DISPATCH`` so no worker may claim it; an in-flight
    cancellation sets ``cancel_requested`` and raises the fencing epoch, sealing
    a :class:`CancellationFenceReceipt` that makes a 1-millisecond-later publish
    impossible and moves the row to ``CANCELLED_FENCED``.

Boundary note (why there is no ``import sqlite3`` here)
-------------------------------------------------------
``tests/architecture/test_execution_boundary_enforcement.py`` forbids any
database/provider import in this package: the execution plane must stay
provider-neutral.  Rather than weakening that law, the durable store is
*injected*: :class:`DurableQueueState` takes a ``connection_factory`` (and the
driver's integrity-exception types, so schema violations can be translated into
the typed error) and owns the durability contract as static SQL
(``journal_mode=WAL``, ``synchronous=FULL``, ``foreign_keys=ON``,
``busy_timeout=5000``) plus ``BEGIN IMMEDIATE``.  The composition root supplies
``sqlite3``; this module supplies the invariants.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import re
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

__all__ = [
    "AmbiguousHeartbeatTakeoverError",
    "AttemptScopedRenderPublisher",
    "AttemptPublishError",
    "CONNECTION_PRAGMAS",
    "CancellationContractError",
    "CancellationFenceReceipt",
    "CancellationOutcome",
    "DurableQueueState",
    "HeartbeatLiveness",
    "HeartbeatLivenessError",
    "InFlightSchemaInvariantStore",
    "InFlightSchemaViolationError",
    "LiveWorkerTakeoverForbiddenError",
    "PublishedArtifact",
    "QuarantineEntry",
    "QuarantineRetentionError",
    "QuarantineRetentionGovernor",
    "QueueCancellationBoundaryCoordinator",
    "QueueHeartbeatLivenessMonitor",
    "QueueReliabilityError",
    "RetentionReport",
    "SingleOwnerQueueStartupGuard",
    "SingleOwnerStartupConflictError",
    "StagedArtifact",
    "StaleAttemptPublishError",
    "TakeoverReceipt",
]

#: Journal/durability pragmas, applied to *every* connection this module opens.
#: ``synchronous=FULL`` is what makes a committed claim survive a power cut, and
#: ``busy_timeout`` is a stated number rather than a hope.
CONNECTION_PRAGMAS: tuple[str, ...] = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=FULL",
    "PRAGMA foreign_keys=ON",
    "PRAGMA busy_timeout=5000",
)

#: The closed set of queue statuses this module may write.
QUEUE_STATUSES: tuple[str, ...] = (
    "QUEUED",
    "IN_FLIGHT",
    "COMPLETED",
    "FAILED",
    "CANCELLED_PRE_DISPATCH",
    "CANCELLED_FENCED",
)

#: The closed set of heartbeat states (Rule B treats two of them as *not* proof
#: of death).
HEARTBEAT_STATES: tuple[str, ...] = ("ACTIVE", "UNKNOWN_UPGRADE", "EXPIRED")

#: A single path component must be a conservative token (no traversal, no NUL).
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_LEASE_KEY = "queue-owner"
_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")

_QUEUE_COLUMNS = (
    "job_id",
    "status",
    "attempt_id",
    "attempt_epoch",
    "worker_id",
    "started_at_ns",
    "nominal_duration_ns",
    "last_heartbeat_ns",
    "heartbeat_seq",
    "heartbeat_state",
    "cancel_requested",
    "fencing_epoch",
    "published_path",
    "published_sha256",
    "published_at_ns",
)

_SCHEMA_QUEUE_STATE = """
CREATE TABLE IF NOT EXISTS queue_state (
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (
        status IN ('QUEUED', 'IN_FLIGHT', 'COMPLETED', 'FAILED',
                   'CANCELLED_PRE_DISPATCH', 'CANCELLED_FENCED')
    ),
    attempt_id TEXT,
    attempt_epoch INTEGER NOT NULL DEFAULT 0 CHECK (attempt_epoch >= 0),
    worker_id TEXT,
    started_at_ns INTEGER,
    nominal_duration_ns INTEGER NOT NULL DEFAULT 0 CHECK (nominal_duration_ns >= 0),
    last_heartbeat_ns INTEGER,
    heartbeat_seq INTEGER NOT NULL DEFAULT 0 CHECK (heartbeat_seq >= 0),
    heartbeat_state TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (
        heartbeat_state IN ('ACTIVE', 'UNKNOWN_UPGRADE', 'EXPIRED')
    ),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
    fencing_epoch INTEGER NOT NULL DEFAULT 0 CHECK (fencing_epoch >= 0),
    published_path TEXT,
    published_sha256 TEXT,
    published_at_ns INTEGER,
    CHECK (
        status != 'IN_FLIGHT'
        OR (
            started_at_ns IS NOT NULL
            AND started_at_ns > 0
            AND attempt_id IS NOT NULL
            AND length(attempt_id) > 0
            AND attempt_epoch >= 1
            AND worker_id IS NOT NULL
            AND length(worker_id) > 0
        )
    )
)
"""

_SCHEMA_OWNER_LEASE = """
CREATE TABLE IF NOT EXISTS queue_owner_lease (
    lease_key TEXT PRIMARY KEY,
    owner_pid INTEGER NOT NULL CHECK (owner_pid > 0),
    owner_boot_id TEXT NOT NULL CHECK (length(owner_boot_id) > 0),
    owner_epoch INTEGER NOT NULL CHECK (owner_epoch >= 1),
    acquired_at_ns INTEGER NOT NULL CHECK (acquired_at_ns > 0),
    released_at_ns INTEGER
)
"""

_SCHEMA_QUARANTINE = """
CREATE TABLE IF NOT EXISTS quarantine_ledger (
    quarantine_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    sha256_hex TEXT NOT NULL CHECK (length(sha256_hex) = 64),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    quarantined_at_ns INTEGER NOT NULL CHECK (quarantined_at_ns > 0),
    forensic_hold INTEGER NOT NULL DEFAULT 0 CHECK (forensic_hold IN (0, 1)),
    reason TEXT NOT NULL CHECK (length(reason) > 0)
)
"""

_SCHEMA_CANCELLATION = """
CREATE TABLE IF NOT EXISTS cancellation_fence_receipt (
    receipt_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    attempt_epoch INTEGER NOT NULL CHECK (attempt_epoch >= 1),
    fencing_epoch INTEGER NOT NULL CHECK (fencing_epoch >= 1),
    requested_at_ns INTEGER NOT NULL CHECK (requested_at_ns > 0),
    UNIQUE (job_id, fencing_epoch)
)
"""

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    _SCHEMA_QUEUE_STATE,
    _SCHEMA_OWNER_LEASE,
    _SCHEMA_QUARANTINE,
    _SCHEMA_CANCELLATION,
)


# --------------------------------------------------------------------------- #
# Typed failures — every refusal is nameable by its caller
# --------------------------------------------------------------------------- #
class QueueReliabilityError(RuntimeError):
    """Base class for every fail-closed queue-reliability refusal."""


class InFlightSchemaViolationError(QueueReliabilityError):
    """The database refused a row that violated the in-flight schema invariant."""


class SingleOwnerStartupConflictError(QueueReliabilityError):
    """Another live owner already holds single-owner authority over this queue."""


class HeartbeatLivenessError(QueueReliabilityError):
    """A heartbeat operation was asked about a job that cannot answer it."""


class LiveWorkerTakeoverForbiddenError(QueueReliabilityError):
    """Rule A — the heartbeat is fresh, so the worker owns the job; no takeover."""


class AmbiguousHeartbeatTakeoverError(QueueReliabilityError):
    """Rule B — the heartbeat is absent/unknown, which is not proof of death."""


class StaleAttemptPublishError(QueueReliabilityError):
    """A publication was refused: the attempt is stale, or the job was cancelled."""

    def __init__(self, reason: str, *, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


class AttemptPublishError(QueueReliabilityError):
    """A publication could not be prepared (bad path, missing/!regular file)."""


class QuarantineRetentionError(QueueReliabilityError):
    """A quarantine record could not be created or evicted safely."""


class CancellationContractError(QueueReliabilityError):
    """A cancellation was requested for a job the contract cannot cancel."""


# --------------------------------------------------------------------------- #
# Injected-connection helpers
# --------------------------------------------------------------------------- #
def _safe_component(value: str, *, field_name: str) -> str:
    """Reject anything that is not a single conservative path component."""
    if not isinstance(value, str) or not value:
        raise AttemptPublishError(f"{field_name} must be a non-empty string")
    if not _SAFE_COMPONENT.match(value):
        raise AttemptPublishError(
            f"{field_name} must match {_SAFE_COMPONENT.pattern!r}; got {value!r}"
        )
    return value


def _sha256_file(path: Path) -> tuple[str, int]:
    """Return ``(hex digest, size)`` of a regular file, refused if not regular."""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise AttemptPublishError(f"not a regular file: {path}")
    digest = hashlib.sha256()
    total = 0
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _no_symlink_ancestors(root: Path, parts: tuple[str, ...]) -> None:
    """Refuse a path whose existing components include a symlink."""
    current = root
    for part in parts:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            return
        if stat.S_ISLNK(mode):
            raise AttemptPublishError(f"symlinks are not allowed in publish paths: {current}")


class DurableQueueState:
    """Connection lifecycle, WAL durability and schema ownership for the queue.

    The driver is injected (``connection_factory``) because this package may not
    import a database: the composition root passes ``sqlite3.connect``.  Every
    transaction is ``BEGIN IMMEDIATE`` so a fenced read-modify-write cannot
    interleave with another writer.
    """

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        integrity_errors: tuple[type[BaseException], ...] = (),
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self._connection_factory = connection_factory
        self.integrity_errors = tuple(integrity_errors)
        self.clock_ns = clock_ns
        self._closed = False

    # -- lifecycle ------------------------------------------------------- #
    def open(self) -> DurableQueueState:
        """Verify the schema can be created; return ``self`` for chaining."""
        with self.transaction():
            pass
        return self

    def close(self) -> None:
        """Mark the state closed; every later transaction fails closed."""
        self._closed = True

    def __enter__(self) -> DurableQueueState:
        return self.open()

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- connection plumbing --------------------------------------------- #
    def _connect(self) -> Any:
        connection = self._connection_factory()
        for pragma in CONNECTION_PRAGMAS:
            connection.execute(pragma)
        return connection

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        """Yield a connection inside ``BEGIN IMMEDIATE``; commit or roll back."""
        if self._closed:
            raise QueueReliabilityError("the durable queue state is closed")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA_STATEMENTS:
                connection.execute(statement)
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    # -- shared reads ----------------------------------------------------- #
    def read_row(self, connection: Any, job_id: str) -> dict[str, Any] | None:
        """Read one queue row as a mapping (``None`` when the job is unknown)."""
        row = connection.execute(
            "SELECT " + ", ".join(_QUEUE_COLUMNS) + " FROM queue_state WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            return None
        return dict(zip(_QUEUE_COLUMNS, row, strict=True))

    def get_row(self, job_id: str) -> dict[str, Any] | None:
        """Read one queue row in its own transaction."""
        with self.transaction() as connection:
            return self.read_row(connection, job_id)

    def translate_integrity_error(self, exc: BaseException) -> NoReturn:
        """Convert the driver's integrity exception into the typed refusal."""
        raise InFlightSchemaViolationError(str(exc)) from exc


# --------------------------------------------------------------------------- #
# task-259 — schema-level in-flight invariants
# --------------------------------------------------------------------------- #
class InFlightSchemaInvariantStore:
    """Queue state whose *in-flight* invariant is enforced by the schema."""

    def __init__(self, state: DurableQueueState) -> None:
        self._state = state

    def enqueue(self, job_id: str, *, nominal_duration_ns: int = 0) -> None:
        """Insert a ``QUEUED`` job (idempotent for an existing job id)."""
        if nominal_duration_ns < 0:
            raise ValueError("nominal_duration_ns must be >= 0")
        with self._state.transaction() as connection:
            connection.execute(
                "INSERT INTO queue_state (job_id, status, nominal_duration_ns)"
                " VALUES (?, 'QUEUED', ?) ON CONFLICT(job_id) DO NOTHING",
                (job_id, nominal_duration_ns),
            )

    def claim_in_flight(
        self,
        job_id: str,
        *,
        attempt_id: str,
        attempt_epoch: int,
        worker_id: str,
        started_at_ns: int,
    ) -> None:
        """Move a job to ``IN_FLIGHT``; the schema decides whether the row is legal."""
        with self._state.transaction() as connection:
            try:
                connection.execute(
                    "UPDATE queue_state SET status = 'IN_FLIGHT', attempt_id = ?,"
                    " attempt_epoch = ?, worker_id = ?, started_at_ns = ?,"
                    " fencing_epoch = MAX(fencing_epoch, ?)"
                    " WHERE job_id = ?",
                    (attempt_id, attempt_epoch, worker_id, started_at_ns, attempt_epoch, job_id),
                )
            except self._state.integrity_errors as exc:
                self._state.translate_integrity_error(exc)

    def get(self, job_id: str) -> dict[str, Any] | None:
        """Return the stored row for ``job_id`` (``None`` when unknown)."""
        return self._state.get_row(job_id)


# --------------------------------------------------------------------------- #
# task-263 — process-level single-owner guard
# --------------------------------------------------------------------------- #
def _read_boot_id() -> str:
    """Return the kernel boot id, or a stable fallback when ``/proc`` is absent."""
    try:
        return _BOOT_ID_PATH.read_text(encoding="ascii").strip() or "unknown-boot"
    except OSError:
        return "unknown-boot"


def _pid_alive(pid: int) -> bool:
    """True when a process with ``pid`` exists (``PermissionError`` counts as alive)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SingleOwnerQueueStartupGuard:
    """Exclusive, fail-closed ownership of one queue database."""

    def __init__(
        self,
        state: DurableQueueState,
        lock_path: str | Path,
        *,
        owner_pid: int | None = None,
        owner_boot_id: str | None = None,
        pid_alive: Callable[[int], bool] = _pid_alive,
    ) -> None:
        self._state = state
        self.lock_path = Path(lock_path)
        self._owner_pid = os.getpid() if owner_pid is None else owner_pid
        self._owner_boot_id = _read_boot_id() if owner_boot_id is None else owner_boot_id
        self._pid_alive = pid_alive
        self._fd: int | None = None
        self.owner_epoch = 0

    # -- lock file ------------------------------------------------------- #
    def _lock(self) -> int:
        fd = os.open(
            self.lock_path,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise SingleOwnerStartupConflictError(
                    "another process holds the exclusive queue-owner lock"
                ) from exc
            raise
        return fd

    def acquire(self, *, acquired_at_ns: int | None = None) -> int:
        """Acquire ownership; return the durable owner epoch."""
        stamp = self._state.clock_ns() if acquired_at_ns is None else acquired_at_ns
        fd = self._lock()
        try:
            with self._state.transaction() as connection:
                row = connection.execute(
                    "SELECT owner_pid, owner_boot_id, owner_epoch, released_at_ns"
                    " FROM queue_owner_lease WHERE lease_key = ?",
                    (_LEASE_KEY,),
                ).fetchone()
                previous_epoch = 0
                if row is not None:
                    previous_epoch = int(row[2])
                    active = row[3] is None
                    same_owner = int(row[0]) == self._owner_pid and str(row[1]) == (
                        self._owner_boot_id
                    )
                    if active and not same_owner and self._pid_alive(int(row[0])):
                        raise SingleOwnerStartupConflictError(
                            "a live owner already holds the queue lease "
                            f"(pid={int(row[0])}, epoch={previous_epoch})"
                        )
                epoch = previous_epoch + 1
                connection.execute(
                    "INSERT INTO queue_owner_lease"
                    " (lease_key, owner_pid, owner_boot_id, owner_epoch,"
                    " acquired_at_ns, released_at_ns)"
                    " VALUES (?, ?, ?, ?, ?, NULL)"
                    " ON CONFLICT(lease_key) DO UPDATE SET"
                    " owner_pid = excluded.owner_pid,"
                    " owner_boot_id = excluded.owner_boot_id,"
                    " owner_epoch = excluded.owner_epoch,"
                    " acquired_at_ns = excluded.acquired_at_ns,"
                    " released_at_ns = NULL",
                    (_LEASE_KEY, self._owner_pid, self._owner_boot_id, epoch, stamp),
                )
            self._fd = fd
            self.owner_epoch = epoch
            return epoch
        except BaseException:
            # The lock is released, never leaked, when the lease write refuses.
            os.close(fd)
            raise

    def release(self, *, released_at_ns: int | None = None) -> None:
        """Release the OS lock and durably mark the lease released (idempotent)."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        stamp = self._state.clock_ns() if released_at_ns is None else released_at_ns
        try:
            with self._state.transaction() as connection:
                connection.execute(
                    "UPDATE queue_owner_lease SET released_at_ns = ?"
                    " WHERE lease_key = ? AND released_at_ns IS NULL",
                    (stamp, _LEASE_KEY),
                )
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        self.owner_epoch = 0

    def __enter__(self) -> SingleOwnerQueueStartupGuard:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


# --------------------------------------------------------------------------- #
# task-256 — heartbeat liveness (slow worker vs dead worker)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class HeartbeatLiveness:
    """The honest classification of one job's heartbeat."""

    job_id: str
    status: str
    state: str  # NOT_RUNNING | ACTIVE | STALE | UNKNOWN | EXPIRED | TERMINAL
    age_ns: int | None
    takeover_permitted: bool


@dataclass(frozen=True)
class TakeoverReceipt:
    """Proof that a stale attempt was fenced and a new one installed."""

    job_id: str
    previous_attempt_id: str
    previous_attempt_epoch: int
    attempt_id: str
    attempt_epoch: int
    worker_id: str
    fenced_at_ns: int


class QueueHeartbeatLivenessMonitor:
    """Decides liveness from the durable heartbeat, never from duration."""

    def __init__(
        self,
        state: DurableQueueState,
        *,
        heartbeat_timeout_ns: int,
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        if heartbeat_timeout_ns <= 0:
            raise ValueError("heartbeat_timeout_ns must be > 0")
        self._state = state
        self._timeout_ns = heartbeat_timeout_ns
        self.clock_ns = clock_ns

    @property
    def heartbeat_timeout_ns(self) -> int:
        return self._timeout_ns

    # -- writes ---------------------------------------------------------- #
    def record_heartbeat(self, job_id: str, *, now_ns: int | None = None) -> int:
        """Record a fresh heartbeat for an in-flight job; return the sequence number."""
        stamp = self.clock_ns() if now_ns is None else now_ns
        with self._state.transaction() as connection:
            row = self._state.read_row(connection, job_id)
            if row is None:
                raise HeartbeatLivenessError(f"unknown job {job_id!r}")
            if row["status"] != "IN_FLIGHT":
                raise HeartbeatLivenessError(
                    f"job {job_id!r} is {row['status']!r}; only an in-flight job heartbeats"
                )
            return self._write_heartbeat(connection, job_id, stamp, "ACTIVE")

    def mark_unknown_upgrade(self, job_id: str, *, now_ns: int | None = None) -> int:
        """Record ``UNKNOWN_UPGRADE`` (schema migration, no fresh beat yet)."""
        stamp = self.clock_ns() if now_ns is None else now_ns
        with self._state.transaction() as connection:
            row = self._state.read_row(connection, job_id)
            if row is None:
                raise HeartbeatLivenessError(f"unknown job {job_id!r}")
            return self._write_heartbeat(connection, job_id, stamp, "UNKNOWN_UPGRADE")

    def mark_expired(self, job_id: str, *, now_ns: int | None = None) -> int:
        """Record ``EXPIRED`` for a heartbeat already proven stale by a sweeper."""
        stamp = self.clock_ns() if now_ns is None else now_ns
        with self._state.transaction() as connection:
            row = self._state.read_row(connection, job_id)
            if row is None:
                raise HeartbeatLivenessError(f"unknown job {job_id!r}")
            if row["last_heartbeat_ns"] is None:
                raise HeartbeatLivenessError(f"job {job_id!r} has no heartbeat to expire")
            return self._write_heartbeat(connection, job_id, stamp, "EXPIRED")

    def _write_heartbeat(self, connection: Any, job_id: str, stamp: int, state: str) -> int:
        connection.execute(
            "UPDATE queue_state SET last_heartbeat_ns = ?, heartbeat_state = ?,"
            " heartbeat_seq = heartbeat_seq + 1 WHERE job_id = ?",
            (stamp, state, job_id),
        )
        row = connection.execute(
            "SELECT heartbeat_seq FROM queue_state WHERE job_id = ?", (job_id,)
        ).fetchone()
        return int(row[0])

    # -- reads ----------------------------------------------------------- #
    def evaluate(self, job_id: str, *, now_ns: int | None = None) -> HeartbeatLiveness:
        """Classify one job's heartbeat without writing anything."""
        stamp = self.clock_ns() if now_ns is None else now_ns
        with self._state.transaction() as connection:
            row = self._state.read_row(connection, job_id)
        if row is None:
            raise HeartbeatLivenessError(f"unknown job {job_id!r}")
        return self._classify(row, stamp)

    def _classify(self, row: dict[str, Any], now_ns: int) -> HeartbeatLiveness:
        status = str(row["status"])
        job_id = str(row["job_id"])
        if status != "IN_FLIGHT":
            state = "TERMINAL" if status not in ("QUEUED",) else "NOT_RUNNING"
            return HeartbeatLiveness(job_id, status, state, None, False)
        last = row["last_heartbeat_ns"]
        if last is None:
            return HeartbeatLiveness(job_id, status, "UNKNOWN", None, False)
        age = now_ns - int(last)
        heartbeat_state = str(row["heartbeat_state"])
        if heartbeat_state == "UNKNOWN_UPGRADE":
            return HeartbeatLiveness(job_id, status, "UNKNOWN", age, False)
        if heartbeat_state == "EXPIRED":
            return HeartbeatLiveness(job_id, status, "EXPIRED", age, False)
        if age > self._timeout_ns:
            return HeartbeatLiveness(job_id, status, "STALE", age, True)
        return HeartbeatLiveness(job_id, status, "ACTIVE", age, False)

    # -- the takeover decision ------------------------------------------- #
    def attempt_takeover(
        self,
        job_id: str,
        *,
        new_attempt_id: str,
        worker_id: str,
        now_ns: int | None = None,
    ) -> TakeoverReceipt:
        """Rule A/B/C: refuse a live or unproven worker, fence a provably stale one."""
        stamp = self.clock_ns() if now_ns is None else now_ns
        with self._state.transaction() as connection:
            row = self._state.read_row(connection, job_id)
            if row is None:
                raise HeartbeatLivenessError(f"unknown job {job_id!r}")
            status = str(row["status"])
            if status != "IN_FLIGHT":
                raise HeartbeatLivenessError(
                    f"job {job_id!r} is {status!r}; only an in-flight job can be taken over"
                )
            liveness = self._classify(row, stamp)
            if liveness.state in ("UNKNOWN", "EXPIRED"):
                raise AmbiguousHeartbeatTakeoverError(
                    f"job {job_id!r} heartbeat is {liveness.state!r}; automatic takeover "
                    "requires a provably stale ACTIVE heartbeat"
                )
            if not liveness.takeover_permitted:
                started = int(row["started_at_ns"] or 0)
                slow = stamp - started > int(row["nominal_duration_ns"])
                raise LiveWorkerTakeoverForbiddenError(
                    f"job {job_id!r} heartbeat is {liveness.age_ns}ns old "
                    f"(timeout {self._timeout_ns}ns); the worker is live"
                    + (" even though the job exceeded its nominal duration" if slow else "")
                )
            previous_attempt_id = str(row["attempt_id"])
            previous_epoch = int(row["attempt_epoch"])
            next_epoch = previous_epoch + 1
            connection.execute(
                "UPDATE queue_state SET attempt_id = ?, attempt_epoch = ?, worker_id = ?,"
                " started_at_ns = ?, last_heartbeat_ns = ?, heartbeat_state = 'ACTIVE',"
                " heartbeat_seq = heartbeat_seq + 1, fencing_epoch = MAX(fencing_epoch, ?)"
                " WHERE job_id = ? AND attempt_epoch = ?",
                (
                    new_attempt_id,
                    next_epoch,
                    worker_id,
                    stamp,
                    stamp,
                    next_epoch,
                    job_id,
                    previous_epoch,
                ),
            )
        return TakeoverReceipt(
            job_id=job_id,
            previous_attempt_id=previous_attempt_id,
            previous_attempt_epoch=previous_epoch,
            attempt_id=new_attempt_id,
            attempt_epoch=next_epoch,
            worker_id=worker_id,
            fenced_at_ns=stamp,
        )


# --------------------------------------------------------------------------- #
# task-255 — attempt-scoped render publication
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class StagedArtifact:
    """A candidate written inside one attempt's staging directory."""

    path: Path
    sha256_hex: str
    size_bytes: int
    job_id: str
    attempt_id: str
    attempt_epoch: int


@dataclass(frozen=True)
class PublishedArtifact:
    """The receipt of an atomic publication into the authoritative namespace."""

    job_id: str
    attempt_id: str
    attempt_epoch: int
    final_path: Path
    sha256_hex: str
    size_bytes: int
    published_at_ns: int


class AttemptScopedRenderPublisher:
    """Publishes a rendered artifact only while its attempt still owns the job."""

    def __init__(
        self,
        state: DurableQueueState,
        *,
        staging_root: str | Path,
        final_root: str | Path,
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self._state = state
        self.staging_root = Path(staging_root)
        self.final_root = Path(final_root)
        self.clock_ns = clock_ns

    # -- staging ---------------------------------------------------------- #
    def attempt_directory(self, job_id: str, attempt_id: str, attempt_epoch: int) -> Path:
        """Return (and create) ``<staging_root>/<job_id>/<attempt_id>_epoch_<n>``."""
        _safe_component(job_id, field_name="job_id")
        _safe_component(attempt_id, field_name="attempt_id")
        if attempt_epoch < 1:
            raise AttemptPublishError("attempt_epoch must be >= 1")
        self.staging_root.mkdir(parents=True, exist_ok=True)
        job_dir = self.staging_root / job_id
        _no_symlink_ancestors(self.staging_root, (job_id,))
        job_dir.mkdir(exist_ok=True)
        name = f"{attempt_id}_epoch_{attempt_epoch}"
        _no_symlink_ancestors(self.staging_root, (job_id, name))
        directory = job_dir / name
        directory.mkdir(exist_ok=True)
        return directory

    def stage_candidate(
        self,
        job_id: str,
        *,
        attempt_id: str,
        attempt_epoch: int,
        name: str,
        payload: bytes,
    ) -> StagedArtifact:
        """Write ``payload`` with ``O_NOFOLLOW`` + ``fsync`` inside the attempt dir."""
        directory = self.attempt_directory(job_id, attempt_id, attempt_epoch)
        _safe_component(name, field_name="artifact name")
        target = directory / name
        _no_symlink_ancestors(directory, (name,))
        fd = os.open(
            target,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
            0o600,
        )
        try:
            written = 0
            while written < len(payload):
                written += os.write(fd, payload[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        digest, size = _sha256_file(target)
        return StagedArtifact(
            path=target,
            sha256_hex=digest,
            size_bytes=size,
            job_id=job_id,
            attempt_id=attempt_id,
            attempt_epoch=attempt_epoch,
        )

    # -- publication ------------------------------------------------------ #
    def _final_target(self, final_relative_path: str) -> Path:
        candidate = Path(final_relative_path)
        if candidate.is_absolute() or not candidate.parts:
            raise AttemptPublishError("final path must be relative to the final root")
        for part in candidate.parts:
            _safe_component(part, field_name="final path component")
        self.final_root.mkdir(parents=True, exist_ok=True)
        resolved_root = self.final_root.resolve(strict=True)
        _no_symlink_ancestors(self.final_root, candidate.parts)
        # Lexical containment is already guaranteed above (every component is a
        # validated single token, so no ``..`` or absolute part can appear), and
        # the physical symlink check rejects a swapped ancestor before the join.
        target = resolved_root / candidate
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def _verify_staged(self, staged: StagedArtifact, expected_sha256: str) -> str | None:
        """Return a refusal reason when the staged bytes are not what was promised."""
        if not staged.path.exists():
            raise AttemptPublishError(f"staged artifact disappeared: {staged.path}")
        digest, size = _sha256_file(staged.path)
        if digest == expected_sha256 and size == staged.size_bytes:
            return None
        self._discard(staged.path)
        return "DIGEST_MISMATCH"

    @staticmethod
    def _discard(path: Path) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            return

    def _authorize_publication(
        self,
        connection: Any,
        job_id: str,
        attempt_id: str,
        attempt_epoch: int,
    ) -> str | None:
        """Return a refusal reason (and durably mark it) or ``None`` to publish."""
        row = self._state.read_row(connection, job_id)
        if row is None:
            return "UNKNOWN_JOB"
        if int(row["cancel_requested"]) == 1:
            connection.execute(
                "UPDATE queue_state SET status = 'CANCELLED_FENCED' WHERE job_id = ?",
                (job_id,),
            )
            return "CANCELLED"
        if row["status"] != "IN_FLIGHT":
            return "NOT_IN_FLIGHT"
        if row["attempt_id"] != attempt_id or int(row["attempt_epoch"]) != attempt_epoch:
            return "STALE_ATTEMPT"
        return None

    def publish_rendered_artifact(
        self,
        job_id: str,
        *,
        staged: StagedArtifact,
        final_relative_path: str,
        expected_sha256: str,
    ) -> PublishedArtifact:
        """Atomically publish ``staged`` iff its attempt still owns the job."""
        target = self._final_target(final_relative_path)
        refusal = self._verify_staged(staged, expected_sha256)
        stamp = self.clock_ns()
        with self._state.transaction() as connection:
            if refusal is None:
                refusal = self._authorize_publication(
                    connection, job_id, staged.attempt_id, staged.attempt_epoch
                )
            if refusal is not None:
                self._discard(staged.path)
            else:
                os.replace(staged.path, target)
                connection.execute(
                    "UPDATE queue_state SET published_path = ?, published_sha256 = ?,"
                    " published_at_ns = ? WHERE job_id = ?",
                    (str(target), staged.sha256_hex, stamp, job_id),
                )
        if refusal is not None:
            raise StaleAttemptPublishError(
                refusal,
                detail=(
                    f"job={job_id} attempt={staged.attempt_id}"
                    f"/epoch={staged.attempt_epoch} was not authorized to publish"
                ),
            )
        return PublishedArtifact(
            job_id=job_id,
            attempt_id=staged.attempt_id,
            attempt_epoch=staged.attempt_epoch,
            final_path=target,
            sha256_hex=staged.sha256_hex,
            size_bytes=staged.size_bytes,
            published_at_ns=stamp,
        )


# --------------------------------------------------------------------------- #
# task-262 — bounded quarantine retention
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QuarantineEntry:
    """One recorded quarantined artifact."""

    quarantine_id: str
    job_id: str
    attempt_id: str
    file_path: Path
    sha256_hex: str
    size_bytes: int
    quarantined_at_ns: int
    forensic_hold: bool
    reason: str


@dataclass(frozen=True)
class RetentionReport:
    """What the retention policy did, exactly."""

    evicted: tuple[str, ...]
    retained: tuple[str, ...]
    bytes_reclaimed: int


class QuarantineRetentionGovernor:
    """Deterministic, bounded, hold-respecting quarantine retention."""

    def __init__(self, state: DurableQueueState, *, quarantine_root: str | Path) -> None:
        self._state = state
        self.quarantine_root = Path(quarantine_root)

    def record_quarantine(
        self,
        file_path: str | Path,
        *,
        job_id: str,
        attempt_id: str,
        reason: str,
        quarantined_at_ns: int,
        forensic_hold: bool = False,
    ) -> QuarantineEntry:
        """Record one quarantined artifact, hashing the bytes on disk."""
        if not reason:
            raise QuarantineRetentionError("a quarantine record needs a reason")
        path = Path(file_path)
        root = self.quarantine_root
        root.mkdir(parents=True, exist_ok=True)
        resolved_root = root.resolve(strict=True)
        try:
            info = os.lstat(path)
        except FileNotFoundError as exc:
            raise QuarantineRetentionError(f"quarantined file is missing: {path}") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise QuarantineRetentionError(f"quarantined file must be a regular file: {path}")
        if not path.resolve(strict=True).is_relative_to(resolved_root):
            raise QuarantineRetentionError("quarantined file must live under the quarantine root")
        digest, size = _sha256_file(path)
        quarantine_id = hashlib.sha256(
            f"{job_id}:{attempt_id}:{quarantined_at_ns}:{digest}".encode()
        ).hexdigest()[:32]
        with self._state.transaction() as connection:
            connection.execute(
                "INSERT INTO quarantine_ledger (quarantine_id, job_id, attempt_id,"
                " file_path, sha256_hex, size_bytes, quarantined_at_ns, forensic_hold, reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(quarantine_id) DO NOTHING",
                (
                    quarantine_id,
                    job_id,
                    attempt_id,
                    str(path),
                    digest,
                    size,
                    quarantined_at_ns,
                    1 if forensic_hold else 0,
                    reason,
                ),
            )
        return QuarantineEntry(
            quarantine_id=quarantine_id,
            job_id=job_id,
            attempt_id=attempt_id,
            file_path=path,
            sha256_hex=digest,
            size_bytes=size,
            quarantined_at_ns=quarantined_at_ns,
            forensic_hold=forensic_hold,
            reason=reason,
        )

    def entries(self) -> tuple[QuarantineEntry, ...]:
        """Every quarantined entry in deterministic (oldest first, id) order."""
        with self._state.transaction() as connection:
            rows = connection.execute(
                "SELECT quarantine_id, job_id, attempt_id, file_path, sha256_hex,"
                " size_bytes, quarantined_at_ns, forensic_hold, reason"
                " FROM quarantine_ledger ORDER BY quarantined_at_ns ASC, quarantine_id ASC"
            ).fetchall()
        return tuple(
            QuarantineEntry(
                quarantine_id=str(row[0]),
                job_id=str(row[1]),
                attempt_id=str(row[2]),
                file_path=Path(str(row[3])),
                sha256_hex=str(row[4]),
                size_bytes=int(row[5]),
                quarantined_at_ns=int(row[6]),
                forensic_hold=bool(row[7]),
                reason=str(row[8]),
            )
            for row in rows
        )

    def enforce_retention_policy(
        self,
        *,
        now_ns: int,
        max_entries: int,
        max_total_bytes: int,
        min_retention_ns: int,
    ) -> RetentionReport:
        """Evict eligible entries oldest-first until both bounds hold."""
        if max_entries < 0 or max_total_bytes < 0 or min_retention_ns < 0:
            raise QuarantineRetentionError("retention bounds must be >= 0")
        entries = self.entries()
        protected = {
            entry.quarantine_id
            for entry in entries
            if entry.forensic_hold or now_ns - entry.quarantined_at_ns < min_retention_ns
        }
        retained_ids = {entry.quarantine_id for entry in entries}
        total_bytes = sum(entry.size_bytes for entry in entries)
        evicted: list[str] = []
        reclaimed = 0
        for entry in entries:
            over_count = len(retained_ids) > max_entries
            over_bytes = total_bytes > max_total_bytes
            if not (over_count or over_bytes):
                break
            if entry.quarantine_id in protected:
                continue
            self._unlink_safely(entry)
            with self._state.transaction() as connection:
                connection.execute(
                    "DELETE FROM quarantine_ledger WHERE quarantine_id = ?",
                    (entry.quarantine_id,),
                )
            retained_ids.discard(entry.quarantine_id)
            evicted.append(entry.quarantine_id)
            reclaimed += entry.size_bytes
            total_bytes -= entry.size_bytes
        return RetentionReport(
            evicted=tuple(evicted),
            retained=tuple(sorted(retained_ids)),
            bytes_reclaimed=reclaimed,
        )

    def _unlink_safely(self, entry: QuarantineEntry) -> None:
        """Unlink after re-verifying the entry is a regular file under the root."""
        info = os.lstat(entry.file_path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise QuarantineRetentionError(
                f"refusing to evict a non-regular quarantine path: {entry.file_path}"
            )
        os.unlink(entry.file_path)


# --------------------------------------------------------------------------- #
# task-261 — request-queue vs execution-queue cancellation contract
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class CancellationFenceReceipt:
    """The durable proof that an in-flight attempt was fenced off by a cancel."""

    receipt_id: str
    job_id: str
    attempt_id: str
    attempt_epoch: int
    fencing_epoch: int
    requested_at_ns: int


@dataclass(frozen=True)
class CancellationOutcome:
    """Which stage of the two-stage cancellation contract was applied."""

    job_id: str
    stage: str  # PRE_DISPATCH | IN_FLIGHT_FENCED
    status: str
    fencing_epoch: int
    receipt: CancellationFenceReceipt | None


class QueueCancellationBoundaryCoordinator:
    """Enforces the two-stage cancellation state machine."""

    def __init__(
        self,
        state: DurableQueueState,
        *,
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self._state = state
        self.clock_ns = clock_ns

    def cancel(self, job_id: str, *, now_ns: int | None = None) -> CancellationOutcome:
        """Cancel at the right stage, or refuse the request fail-closed."""
        stamp = self.clock_ns() if now_ns is None else now_ns
        with self._state.transaction() as connection:
            row = self._state.read_row(connection, job_id)
            if row is None:
                raise CancellationContractError(f"unknown job {job_id!r}")
            status = str(row["status"])
            if status == "QUEUED":
                connection.execute(
                    "UPDATE queue_state SET status = 'CANCELLED_PRE_DISPATCH'"
                    " WHERE job_id = ? AND status = 'QUEUED'",
                    (job_id,),
                )
                return CancellationOutcome(
                    job_id=job_id,
                    stage="PRE_DISPATCH",
                    status="CANCELLED_PRE_DISPATCH",
                    fencing_epoch=int(row["fencing_epoch"]),
                    receipt=None,
                )
            if status != "IN_FLIGHT":
                raise CancellationContractError(
                    f"job {job_id!r} is {status!r}; the cancellation contract covers only"
                    " queued and in-flight jobs"
                )
            attempt_epoch = int(row["attempt_epoch"])
            fencing_epoch = attempt_epoch + 1
            receipt_id = hashlib.sha256(
                f"{job_id}:{row['attempt_id']}:{attempt_epoch}:{fencing_epoch}".encode()
            ).hexdigest()[:32]
            connection.execute(
                "UPDATE queue_state SET cancel_requested = 1, fencing_epoch = ? WHERE job_id = ?",
                (fencing_epoch, job_id),
            )
            connection.execute(
                "INSERT INTO cancellation_fence_receipt (receipt_id, job_id, attempt_id,"
                " attempt_epoch, fencing_epoch, requested_at_ns)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(receipt_id) DO NOTHING",
                (
                    receipt_id,
                    job_id,
                    str(row["attempt_id"]),
                    attempt_epoch,
                    fencing_epoch,
                    stamp,
                ),
            )
        receipt = CancellationFenceReceipt(
            receipt_id=receipt_id,
            job_id=job_id,
            attempt_id=str(row["attempt_id"]),
            attempt_epoch=attempt_epoch,
            fencing_epoch=fencing_epoch,
            requested_at_ns=stamp,
        )
        return CancellationOutcome(
            job_id=job_id,
            stage="IN_FLIGHT_FENCED",
            status="IN_FLIGHT",
            fencing_epoch=fencing_epoch,
            receipt=receipt,
        )

    def receipts(self, job_id: str) -> tuple[CancellationFenceReceipt, ...]:
        """Every fence receipt recorded for ``job_id`` (deterministic order)."""
        with self._state.transaction() as connection:
            rows = connection.execute(
                "SELECT receipt_id, job_id, attempt_id, attempt_epoch, fencing_epoch,"
                " requested_at_ns FROM cancellation_fence_receipt WHERE job_id = ?"
                " ORDER BY fencing_epoch ASC, receipt_id ASC",
                (job_id,),
            ).fetchall()
        return tuple(
            CancellationFenceReceipt(
                receipt_id=str(row[0]),
                job_id=str(row[1]),
                attempt_id=str(row[2]),
                attempt_epoch=int(row[3]),
                fencing_epoch=int(row[4]),
                requested_at_ns=int(row[5]),
            )
            for row in rows
        )
