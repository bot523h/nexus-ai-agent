"""Kleppmann-style monotonic multi-host lease fencing with ABA split-brain refusal.

Forensic finding (Wave 7): a lease that is only guarded by wall-clock expiry is
unsafe across hosts. A paused *zombie* worker resumes after its lease expired,
believes it still owns the resource (its local ``mtime``/wall clock may even
be skewed backwards) and writes over the new owner's data — the ABA problem.

This module closes the gap with the three primitives Kleppmann prescribes:

1. **Monotonic fencing tokens.** Every lease acquisition — fresh, renewed or
   taken over — mints a strictly increasing 64-bit ``fencing_token`` from a
   persistence-backed ``AUTOINCREMENT`` sequence inside ``BEGIN IMMEDIATE``.
   Tokens never repeat and never go backwards, even across host restarts.
2. **Storage-target fence.** :meth:`FencedLeaseLedger.verify_and_advance_storage_fence`
   is the only way a writer commits. A token that is ``<=`` the resource's
   storage high-watermark is rejected deterministically with
   :class:`StaleFencingTokenError` (``ABA_SPLIT_BRAIN_PREVENTED``). The
   decision uses the ledger's *monotonic* clock, never the writer's wall clock.
3. **Causal ordering under skew.** Host-reported timestamps are tracked against
   the ledger's Lamport clock ``L(e) = max(L_local, L_msg) + 1``. When
   ``|delta_wall| > tau_max_skew`` a :class:`ClockSkewAnomaly` is recorded and
   every ordering decision relies exclusively on
   ``(epoch_id, fencing_token, lamport_clock)``.

SQLite is configured ``journal_mode=WAL; synchronous=FULL; foreign_keys=ON;
busy_timeout=5000`` and every mutation runs in an explicit ``BEGIN IMMEDIATE``
transaction so concurrent multi-process challengers serialise on the write
lock: at most one of them can mint token ``t_{k+1}``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Final, Literal

__all__ = [
    "ABA_SPLIT_BRAIN_PREVENTED",
    "ClockSkewAnomaly",
    "ClosedLedgerError",
    "FenceCommitReceipt",
    "FenceRejectReason",
    "FencedLeaseLedger",
    "FencingError",
    "LeaseDisposition",
    "LeaseGrant",
    "LeaseHeldError",
    "LeaseSealMismatchError",
    "LeaseStillHeldError",
    "StaleFencingTokenError",
    "UnknownFencingTokenError",
    "canonical_seal_bytes",
]

ABA_SPLIT_BRAIN_PREVENTED: Final[Literal["ABA_SPLIT_BRAIN_PREVENTED"]] = "ABA_SPLIT_BRAIN_PREVENTED"

FenceRejectReason = Literal[
    "ABA_SPLIT_BRAIN_PREVENTED",
    "SUPERSEDED_FENCING_TOKEN",
    "EXPIRED_LEASE_TOKEN",
    "UNKNOWN_FENCING_TOKEN",
]

_SEAL_VERSION: Final[int] = 1
_MAX_KEY_CHARS: Final[int] = 256
_HEX64_LEN: Final[int] = 64


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class FencingError(RuntimeError):
    """Base class for every fenced-lease refusal."""


class ClosedLedgerError(FencingError):
    """The ledger's SQLite connection has been closed."""


class LeaseHeldError(FencingError):
    """Another host holds a live lease on the resource."""

    def __init__(self, message: str, *, holder: LeaseGrant) -> None:
        super().__init__(message)
        self.holder = holder


class LeaseStillHeldError(LeaseHeldError):
    """A takeover was attempted while the current lease had not expired."""


class StaleFencingTokenError(FencingError):
    """The storage fence rejected a write carrying an obsolete token."""

    def __init__(self, reason: FenceRejectReason, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason: FenceRejectReason = reason
        self.detail = detail


class UnknownFencingTokenError(StaleFencingTokenError):
    """The presented token was never issued for this resource."""

    def __init__(self, detail: str) -> None:
        super().__init__("UNKNOWN_FENCING_TOKEN", detail)


class LeaseSealMismatchError(FencingError):
    """A persisted grant or fence commit failed HMAC verification."""


# --------------------------------------------------------------------------- #
# Value objects (deeply immutable: str/int/enum fields only)
# --------------------------------------------------------------------------- #


class LeaseDisposition(str, Enum):
    """How a grant came into existence."""

    GRANTED = "GRANTED"
    RENEWED = "RENEWED"
    TAKEN_OVER = "TAKEN_OVER"


@dataclass(frozen=True)
class LeaseGrant:
    """One immutable lease grant bound to a monotonic fencing token."""

    resource_key: str
    fencing_token: int
    epoch_id: int
    owner_host_id: str
    acquired_ns: int
    lease_duration_ns: int
    expires_at_ns: int
    lamport_clock: int
    disposition: LeaseDisposition
    hmac_seal: str

    def seal_fields(self) -> dict[str, Any]:
        return {
            "v": _SEAL_VERSION,
            "resource_key": self.resource_key,
            "fencing_token": self.fencing_token,
            "epoch_id": self.epoch_id,
            "owner_host_id": self.owner_host_id,
            "acquired_ns": self.acquired_ns,
            "lease_duration_ns": self.lease_duration_ns,
            "expires_at_ns": self.expires_at_ns,
            "lamport_clock": self.lamport_clock,
        }


@dataclass(frozen=True)
class FenceCommitReceipt:
    """Proof that the storage target accepted exactly one fenced write."""

    resource_key: str
    committed_token: int
    previous_high_watermark: int
    epoch_id: int
    payload_sha256: str
    committed_ns: int
    lamport_clock: int
    hmac_seal: str

    def seal_fields(self) -> dict[str, Any]:
        return {
            "v": _SEAL_VERSION,
            "resource_key": self.resource_key,
            "committed_token": self.committed_token,
            "previous_high_watermark": self.previous_high_watermark,
            "epoch_id": self.epoch_id,
            "payload_sha256": self.payload_sha256,
            "committed_ns": self.committed_ns,
            "lamport_clock": self.lamport_clock,
        }


@dataclass(frozen=True)
class ClockSkewAnomaly:
    """A host-reported clock disagrees with the ledger beyond ``max_skew_ns``."""

    host_id: str
    skew_ns: int
    drift_ns: int
    max_skew_ns: int
    lamport_clock: int
    ordering_authority: Literal["EPOCH_ID_FENCING_TOKEN_LAMPORT"] = "EPOCH_ID_FENCING_TOKEN_LAMPORT"


@dataclass(frozen=True)
class HostHeartbeatReport:
    """Result of one heartbeat: Lamport tick plus any skew anomaly."""

    host_id: str
    lamport_clock: int
    skew_ns: int
    drift_ns: int
    anomaly: ClockSkewAnomaly | None
    ordering_authority: Literal["EPOCH_ID_FENCING_TOKEN_LAMPORT"] = "EPOCH_ID_FENCING_TOKEN_LAMPORT"


def canonical_seal_bytes(fields: Mapping[str, Any]) -> bytes:
    """Deterministic UTF-8 canonical JSON (sorted keys, compact separators).

    Only str/int values are ever placed in a seal payload, so the byte layout
    is identical on every host regardless of locale or float formatting.
    """
    return json.dumps(
        dict(fields), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _seal(key: bytes, fields: Mapping[str, Any]) -> str:
    return hmac.new(key, canonical_seal_bytes(fields), hashlib.sha256).hexdigest()


def _require_text(name: str, value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > _MAX_KEY_CHARS:
        raise ValueError(f"{name} must be a non-empty string of at most {_MAX_KEY_CHARS} chars")
    if any(ord(ch) < 0x20 for ch in value):
        raise ValueError(f"{name} must not contain control characters")
    return value


def _require_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int")
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _require_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int")
    return value


def _require_hex64(name: str, value: object) -> str:
    if not isinstance(value, str) or len(value) != _HEX64_LEN:
        raise ValueError(f"{name} must be a 64-character hex digest")
    try:
        bytes.fromhex(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be hexadecimal") from exc
    return value.lower()


_SCHEMA: Final[tuple[str, ...]] = (
    "CREATE TABLE IF NOT EXISTS lease_resources ("
    " resource_key TEXT PRIMARY KEY,"
    " high_watermark_token INTEGER NOT NULL,"
    " epoch_id INTEGER NOT NULL,"
    " owner_host_id TEXT NOT NULL,"
    " acquired_ns INTEGER NOT NULL,"
    " lease_duration_ns INTEGER NOT NULL,"
    " expires_at_ns INTEGER NOT NULL,"
    " lamport_clock INTEGER NOT NULL,"
    " hmac_seal TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS lease_tokens ("
    " fencing_token INTEGER PRIMARY KEY AUTOINCREMENT,"
    " resource_key TEXT NOT NULL,"
    " epoch_id INTEGER NOT NULL,"
    " owner_host_id TEXT NOT NULL,"
    " acquired_ns INTEGER NOT NULL,"
    " lease_duration_ns INTEGER NOT NULL,"
    " expires_at_ns INTEGER NOT NULL,"
    " lamport_clock INTEGER NOT NULL,"
    " disposition TEXT NOT NULL,"
    " hmac_seal TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS lease_tokens_resource_idx"
    " ON lease_tokens(resource_key, fencing_token)",
    "CREATE TABLE IF NOT EXISTS storage_fences ("
    " resource_key TEXT PRIMARY KEY,"
    " high_watermark_token INTEGER NOT NULL,"
    " payload_sha256 TEXT NOT NULL,"
    " committed_ns INTEGER NOT NULL,"
    " lamport_clock INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS storage_fence_commits ("
    " commit_id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " resource_key TEXT NOT NULL,"
    " fencing_token INTEGER NOT NULL,"
    " payload_sha256 TEXT NOT NULL,"
    " committed_ns INTEGER NOT NULL,"
    " lamport_clock INTEGER NOT NULL,"
    " hmac_seal TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS host_heartbeats ("
    " host_id TEXT PRIMARY KEY,"
    " last_wall_ns INTEGER NOT NULL,"
    " last_monotonic_ns INTEGER NOT NULL,"
    " lamport_clock INTEGER NOT NULL,"
    " skew_ns INTEGER NOT NULL,"
    " drift_ns INTEGER NOT NULL,"
    " anomaly TEXT)",
    "CREATE TABLE IF NOT EXISTS ledger_clock ("
    " id INTEGER PRIMARY KEY CHECK (id = 1),"
    " lamport INTEGER NOT NULL)",
)


# --------------------------------------------------------------------------- #
# The ledger
# --------------------------------------------------------------------------- #


class FencedLeaseLedger:
    """SQLite WAL ledger that is the single fencing authority for every host.

    The ledger's own monotonic clock is the only clock that decides lease
    expiry; host-reported wall clocks are recorded (and flagged when skewed)
    but never trusted for ordering. Pass ``monotonic_now_ns`` /
    ``wall_now_ns`` callables to make time deterministic in tests.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        sealing_key: bytes,
        max_skew_ns: int = 2_000_000_000,
        monotonic_now_ns: Callable[[], int] = time.monotonic_ns,
        wall_now_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        if not isinstance(sealing_key, (bytes, bytearray)) or len(sealing_key) < 16:
            raise ValueError("sealing_key must be at least 16 bytes of key material")
        self._key = bytes(sealing_key)
        self._max_skew_ns = _require_int("max_skew_ns", max_skew_ns)
        if self._max_skew_ns < 0:
            raise ValueError("max_skew_ns must be non-negative")
        self._mono_now = monotonic_now_ns
        self._wall_now = wall_now_ns
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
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
            conn.execute("INSERT OR IGNORE INTO ledger_clock (id, lamport) VALUES (1, 0)")

    # -- lifecycle -----------------------------------------------------------

    def _configure_pragmas(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def _ensure_open(self) -> None:
        if self._closed:
            raise ClosedLedgerError("FencedLeaseLedger SQLite connection is closed")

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

    def __enter__(self) -> FencedLeaseLedger:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"FencedLeaseLedger(path={str(self._path)!r}, sealing_key=<redacted>)"

    def __str__(self) -> str:
        return repr(self)

    # -- introspection -------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    @property
    def max_skew_ns(self) -> int:
        return self._max_skew_ns

    def seal(self, fields: Mapping[str, Any]) -> str:
        """HMAC-SHA256 over the canonical seal bytes (exposed for verification)."""
        return _seal(self._key, fields)

    def verify_grant_seal(self, grant: LeaseGrant) -> bool:
        return hmac.compare_digest(self.seal(grant.seal_fields()), grant.hmac_seal)

    def verify_receipt_seal(self, receipt: FenceCommitReceipt) -> bool:
        return hmac.compare_digest(self.seal(receipt.seal_fields()), receipt.hmac_seal)

    def _row_to_grant(self, row: sqlite3.Row, disposition: str) -> LeaseGrant:
        return LeaseGrant(
            resource_key=str(row["resource_key"]),
            fencing_token=int(row["fencing_token"]),
            epoch_id=int(row["epoch_id"]),
            owner_host_id=str(row["owner_host_id"]),
            acquired_ns=int(row["acquired_ns"]),
            lease_duration_ns=int(row["lease_duration_ns"]),
            expires_at_ns=int(row["expires_at_ns"]),
            lamport_clock=int(row["lamport_clock"]),
            disposition=LeaseDisposition(disposition),
            hmac_seal=str(row["hmac_seal"]),
        )

    def current_lease(self, resource_key: str) -> LeaseGrant | None:
        """Return the latest grant for ``resource_key`` (expired or not)."""
        self._ensure_open()
        key = _require_text("resource_key", resource_key)
        with self._lock:
            row = self._conn.execute(
                "SELECT t.fencing_token AS fencing_token, t.epoch_id AS epoch_id,"
                " t.owner_host_id AS owner_host_id, t.acquired_ns AS acquired_ns,"
                " t.lease_duration_ns AS lease_duration_ns, t.expires_at_ns AS expires_at_ns,"
                " t.lamport_clock AS lamport_clock, t.disposition AS disposition,"
                " t.hmac_seal AS hmac_seal, ? AS resource_key"
                " FROM lease_tokens t WHERE t.fencing_token ="
                " (SELECT high_watermark_token FROM lease_resources WHERE resource_key = ?)",
                (key, key),
            ).fetchone()
        if row is None:
            return None
        grant = self._row_to_grant(row, str(row["disposition"]))
        if not self.verify_grant_seal(grant):
            raise LeaseSealMismatchError(f"persisted grant for {key!r} failed HMAC verification")
        return grant

    def storage_high_watermark(self, resource_key: str) -> int:
        self._ensure_open()
        key = _require_text("resource_key", resource_key)
        with self._lock:
            row = self._conn.execute(
                "SELECT high_watermark_token FROM storage_fences WHERE resource_key = ?",
                (key,),
            ).fetchone()
        return 0 if row is None else int(row["high_watermark_token"])

    def commit_history(self, resource_key: str) -> tuple[FenceCommitReceipt, ...]:
        self._ensure_open()
        key = _require_text("resource_key", resource_key)
        with self._lock:
            rows = self._conn.execute(
                "SELECT c.fencing_token, c.payload_sha256, c.committed_ns, c.lamport_clock,"
                " c.hmac_seal, r.epoch_id AS epoch_id"
                " FROM storage_fence_commits c JOIN lease_tokens r"
                "   ON r.fencing_token = c.fencing_token"
                " WHERE c.resource_key = ? ORDER BY c.commit_id",
                (key,),
            ).fetchall()
        receipts: list[FenceCommitReceipt] = []
        previous = 0
        for row in rows:
            receipt = FenceCommitReceipt(
                resource_key=key,
                committed_token=int(row["fencing_token"]),
                previous_high_watermark=previous,
                epoch_id=int(row["epoch_id"]),
                payload_sha256=str(row["payload_sha256"]),
                committed_ns=int(row["committed_ns"]),
                lamport_clock=int(row["lamport_clock"]),
                hmac_seal=str(row["hmac_seal"]),
            )
            if not self.verify_receipt_seal(receipt):
                raise LeaseSealMismatchError("persisted fence commit failed HMAC verification")
            receipts.append(receipt)
            previous = receipt.committed_token
        return tuple(receipts)

    def host_anomaly(self, host_id: str) -> ClockSkewAnomaly | None:
        """Return the last recorded skew anomaly for ``host_id`` (or ``None``)."""
        self._ensure_open()
        host = _require_text("host_id", host_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT skew_ns, drift_ns, lamport_clock, anomaly FROM host_heartbeats"
                " WHERE host_id = ?",
                (host,),
            ).fetchone()
        if row is None or row["anomaly"] is None:
            return None
        return ClockSkewAnomaly(
            host_id=host,
            skew_ns=int(row["skew_ns"]),
            drift_ns=int(row["drift_ns"]),
            max_skew_ns=self._max_skew_ns,
            lamport_clock=int(row["lamport_clock"]),
        )

    # -- Lamport + skew bookkeeping (call inside a transaction) ---------------

    def _tick_lamport(self, conn: sqlite3.Connection, host_id: str, resource_key: str) -> int:
        clock = int(
            conn.execute("SELECT lamport FROM ledger_clock WHERE id = 1").fetchone()["lamport"]
        )
        host_row = conn.execute(
            "SELECT lamport_clock FROM host_heartbeats WHERE host_id = ?", (host_id,)
        ).fetchone()
        resource_row = conn.execute(
            "SELECT lamport_clock FROM lease_resources WHERE resource_key = ?",
            (resource_key,),
        ).fetchone()
        observed = max(
            clock,
            int(host_row["lamport_clock"]) if host_row is not None else 0,
            int(resource_row["lamport_clock"]) if resource_row is not None else 0,
        )
        lamport = observed + 1  # L(e) = max(L_local, L_msg) + 1
        conn.execute("UPDATE ledger_clock SET lamport = ? WHERE id = 1", (lamport,))
        return lamport

    def _record_host_clock(
        self,
        conn: sqlite3.Connection,
        *,
        host_id: str,
        wall_clock_ns: int,
        monotonic_ns: int,
        lamport: int,
    ) -> tuple[int, int, ClockSkewAnomaly | None]:
        row = conn.execute(
            "SELECT last_wall_ns, last_monotonic_ns FROM host_heartbeats WHERE host_id = ?",
            (host_id,),
        ).fetchone()
        skew_ns = wall_clock_ns - self._wall_now()
        drift_ns = 0
        if row is not None:
            wall_delta = wall_clock_ns - int(row["last_wall_ns"])
            mono_delta = monotonic_ns - int(row["last_monotonic_ns"])
            drift_ns = wall_delta - mono_delta
        anomaly: ClockSkewAnomaly | None = None
        if abs(skew_ns) > self._max_skew_ns or abs(drift_ns) > self._max_skew_ns:
            anomaly = ClockSkewAnomaly(
                host_id=host_id,
                skew_ns=skew_ns,
                drift_ns=drift_ns,
                max_skew_ns=self._max_skew_ns,
                lamport_clock=lamport,
            )
        conn.execute(
            "INSERT INTO host_heartbeats"
            " (host_id, last_wall_ns, last_monotonic_ns, lamport_clock, skew_ns, drift_ns, anomaly)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(host_id) DO UPDATE SET last_wall_ns = excluded.last_wall_ns,"
            " last_monotonic_ns = excluded.last_monotonic_ns,"
            " lamport_clock = excluded.lamport_clock, skew_ns = excluded.skew_ns,"
            " drift_ns = excluded.drift_ns, anomaly = excluded.anomaly",
            (
                host_id,
                wall_clock_ns,
                monotonic_ns,
                lamport,
                skew_ns,
                drift_ns,
                None if anomaly is None else "CLOCK_SKEW_ANOMALY",
            ),
        )
        return skew_ns, drift_ns, anomaly

    def _mint_token(
        self,
        conn: sqlite3.Connection,
        *,
        resource_key: str,
        epoch_id: int,
        owner_host_id: str,
        acquired_ns: int,
        lease_duration_ns: int,
        lamport: int,
        disposition: LeaseDisposition,
    ) -> LeaseGrant:
        expires_at_ns = acquired_ns + lease_duration_ns
        cursor = conn.execute(
            "INSERT INTO lease_tokens"
            " (resource_key, epoch_id, owner_host_id, acquired_ns, lease_duration_ns,"
            "  expires_at_ns, lamport_clock, disposition, hmac_seal)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, '')",
            (
                resource_key,
                epoch_id,
                owner_host_id,
                acquired_ns,
                lease_duration_ns,
                expires_at_ns,
                lamport,
                disposition.value,
            ),
        )
        token = int(cursor.lastrowid or 0)
        if token <= 0:  # pragma: no cover - AUTOINCREMENT always yields a rowid
            raise FencingError("fencing token sequence did not yield a positive token")
        grant = LeaseGrant(
            resource_key=resource_key,
            fencing_token=token,
            epoch_id=epoch_id,
            owner_host_id=owner_host_id,
            acquired_ns=acquired_ns,
            lease_duration_ns=lease_duration_ns,
            expires_at_ns=expires_at_ns,
            lamport_clock=lamport,
            disposition=disposition,
            hmac_seal=self.seal(
                {
                    "v": _SEAL_VERSION,
                    "resource_key": resource_key,
                    "fencing_token": token,
                    "epoch_id": epoch_id,
                    "owner_host_id": owner_host_id,
                    "acquired_ns": acquired_ns,
                    "lease_duration_ns": lease_duration_ns,
                    "expires_at_ns": expires_at_ns,
                    "lamport_clock": lamport,
                }
            ),
        )
        conn.execute(
            "UPDATE lease_tokens SET hmac_seal = ? WHERE fencing_token = ?",
            (grant.hmac_seal, token),
        )
        conn.execute(
            "INSERT INTO lease_resources"
            " (resource_key, high_watermark_token, epoch_id, owner_host_id, acquired_ns,"
            "  lease_duration_ns, expires_at_ns, lamport_clock, hmac_seal)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(resource_key) DO UPDATE SET high_watermark_token = "
            "excluded.high_watermark_token,"
            " epoch_id = excluded.epoch_id, owner_host_id = excluded.owner_host_id,"
            " acquired_ns = excluded.acquired_ns, lease_duration_ns = excluded.lease_duration_ns,"
            " expires_at_ns = excluded.expires_at_ns, lamport_clock = excluded.lamport_clock,"
            " hmac_seal = excluded.hmac_seal",
            (
                resource_key,
                token,
                epoch_id,
                owner_host_id,
                acquired_ns,
                lease_duration_ns,
                expires_at_ns,
                lamport,
                grant.hmac_seal,
            ),
        )
        return grant

    # -- public verbs --------------------------------------------------------

    def acquire_lease(
        self,
        resource_key: str,
        owner_host_id: str,
        *,
        lease_duration_ns: int,
        wall_clock_ns: int,
        monotonic_ns: int,
    ) -> LeaseGrant:
        """Acquire (or renew) the lease, minting the next monotonic fencing token.

        Raises :class:`LeaseHeldError` when another host's lease is still live
        according to the ledger's monotonic clock. An expired lease is taken
        over into a new epoch; a same-owner re-acquisition renews in place.
        """
        self._ensure_open()
        key = _require_text("resource_key", resource_key)
        owner = _require_text("owner_host_id", owner_host_id)
        duration = _require_positive_int("lease_duration_ns", lease_duration_ns)
        _require_int("wall_clock_ns", wall_clock_ns)
        _require_int("monotonic_ns", monotonic_ns)
        with self._immediate_tx() as conn:
            now = self._mono_now()
            row = conn.execute(
                "SELECT high_watermark_token FROM lease_resources WHERE resource_key = ?",
                (key,),
            ).fetchone()
            if row is not None:
                holder = self._token_row(conn, int(row["high_watermark_token"]))
                if holder is not None and now < self._effective_expiry(conn, holder):
                    if holder.owner_host_id != owner:
                        raise LeaseHeldError(
                            f"resource {key!r} is held by {holder.owner_host_id!r}"
                            f" until monotonic ns {self._effective_expiry(conn, holder)}",
                            holder=holder,
                        )
                    disposition = LeaseDisposition.RENEWED
                    epoch_id = holder.epoch_id
                else:
                    disposition = LeaseDisposition.TAKEN_OVER
                    epoch_id = (holder.epoch_id if holder is not None else 0) + 1
            else:
                disposition = LeaseDisposition.GRANTED
                epoch_id = 1
            lamport = self._tick_lamport(conn, owner, key)
            self._record_host_clock(
                conn,
                host_id=owner,
                wall_clock_ns=wall_clock_ns,
                monotonic_ns=monotonic_ns,
                lamport=lamport,
            )
            return self._mint_token(
                conn,
                resource_key=key,
                epoch_id=epoch_id,
                owner_host_id=owner,
                acquired_ns=now,
                lease_duration_ns=duration,
                lamport=lamport,
                disposition=disposition,
            )

    def release_lease(self, grant: LeaseGrant, *, wall_clock_ns: int, monotonic_ns: int) -> None:
        """Voluntarily release ``grant``; the storage fence is left untouched."""
        self._ensure_open()
        _require_int("wall_clock_ns", wall_clock_ns)
        _require_int("monotonic_ns", monotonic_ns)
        if not self.verify_grant_seal(grant):
            raise LeaseSealMismatchError("grant seal does not verify against this ledger")
        with self._immediate_tx() as conn:
            now = self._mono_now()
            row = conn.execute(
                "SELECT high_watermark_token FROM lease_resources WHERE resource_key = ?",
                (grant.resource_key,),
            ).fetchone()
            if row is None or int(row["high_watermark_token"]) != grant.fencing_token:
                raise StaleFencingTokenError(
                    "SUPERSEDED_FENCING_TOKEN",
                    f"token {grant.fencing_token} is no longer the live grant",
                )
            if now >= self._effective_expiry(conn, grant):
                raise StaleFencingTokenError(
                    "EXPIRED_LEASE_TOKEN",
                    f"token {grant.fencing_token} already expired or was released",
                )
            lamport = self._tick_lamport(conn, grant.owner_host_id, grant.resource_key)
            self._record_host_clock(
                conn,
                host_id=grant.owner_host_id,
                wall_clock_ns=wall_clock_ns,
                monotonic_ns=monotonic_ns,
                lamport=lamport,
            )
            # Token rows are immutable (their seal covers ``expires_at_ns``); the
            # resource row carries the *live* expiry, which a voluntary release
            # shortens to "now". Every holder lookup goes through
            # ``_effective_expiry`` so the release is observed everywhere.
            conn.execute(
                "UPDATE lease_resources SET expires_at_ns = ? WHERE resource_key = ?",
                (now, grant.resource_key),
            )

    def attempt_fenced_takeover(
        self,
        resource_key: str,
        challenger_host_id: str,
        elapsed_monotonic_ns: int,
        *,
        wall_clock_ns: int,
        lease_duration_ns: int,
    ) -> LeaseGrant:
        """Take over an expired lease under multi-process contention.

        ``elapsed_monotonic_ns`` is the challenger's *own* monotonic reading.
        It is compared with the ledger clock only to flag skew; expiry itself
        is decided by the ledger's monotonic clock inside ``BEGIN IMMEDIATE``,
        so of N concurrent challengers exactly one mints ``t_{k+1}`` and every
        other one receives :class:`LeaseStillHeldError` naming the winner.
        """
        self._ensure_open()
        key = _require_text("resource_key", resource_key)
        challenger = _require_text("challenger_host_id", challenger_host_id)
        _require_int("elapsed_monotonic_ns", elapsed_monotonic_ns)
        _require_int("wall_clock_ns", wall_clock_ns)
        duration = _require_positive_int("lease_duration_ns", lease_duration_ns)
        with self._immediate_tx() as conn:
            now = self._mono_now()
            row = conn.execute(
                "SELECT high_watermark_token FROM lease_resources WHERE resource_key = ?",
                (key,),
            ).fetchone()
            holder = (
                None if row is None else self._token_row(conn, int(row["high_watermark_token"]))
            )
            if holder is not None and now < self._effective_expiry(conn, holder):
                raise LeaseStillHeldError(
                    f"lease on {key!r} is still held by {holder.owner_host_id!r}"
                    f" (token {holder.fencing_token}, expires at monotonic ns "
                    f"{self._effective_expiry(conn, holder)},"
                    f" ledger now {now})",
                    holder=holder,
                )
            epoch_id = (holder.epoch_id if holder is not None else 0) + 1
            lamport = self._tick_lamport(conn, challenger, key)
            self._record_host_clock(
                conn,
                host_id=challenger,
                wall_clock_ns=wall_clock_ns,
                monotonic_ns=elapsed_monotonic_ns,
                lamport=lamport,
            )
            return self._mint_token(
                conn,
                resource_key=key,
                epoch_id=epoch_id,
                owner_host_id=challenger,
                acquired_ns=now,
                lease_duration_ns=duration,
                lamport=lamport,
                disposition=LeaseDisposition.TAKEN_OVER,
            )

    def heartbeat(
        self, host_id: str, *, wall_clock_ns: int, monotonic_ns: int
    ) -> HostHeartbeatReport:
        """Record a host heartbeat; flag skew, advance the Lamport clock."""
        self._ensure_open()
        host = _require_text("host_id", host_id)
        _require_int("wall_clock_ns", wall_clock_ns)
        _require_int("monotonic_ns", monotonic_ns)
        with self._immediate_tx() as conn:
            clock = int(
                conn.execute("SELECT lamport FROM ledger_clock WHERE id = 1").fetchone()["lamport"]
            )
            row = conn.execute(
                "SELECT lamport_clock FROM host_heartbeats WHERE host_id = ?", (host,)
            ).fetchone()
            lamport = max(clock, int(row["lamport_clock"]) if row is not None else 0) + 1
            conn.execute("UPDATE ledger_clock SET lamport = ? WHERE id = 1", (lamport,))
            skew_ns, drift_ns, anomaly = self._record_host_clock(
                conn,
                host_id=host,
                wall_clock_ns=wall_clock_ns,
                monotonic_ns=monotonic_ns,
                lamport=lamport,
            )
            return HostHeartbeatReport(
                host_id=host,
                lamport_clock=lamport,
                skew_ns=skew_ns,
                drift_ns=drift_ns,
                anomaly=anomaly,
            )

    def verify_and_advance_storage_fence(
        self,
        resource_key: str,
        fencing_token: int,
        payload_sha256: str,
        *,
        wall_clock_ns: int,
        monotonic_ns: int,
    ) -> FenceCommitReceipt:
        """Storage-target fence: commit iff the token is the live, newest grant.

        Rejection is deterministic and never consults the writer's wall clock:

        * ``token <= high_watermark(resource)`` → ``ABA_SPLIT_BRAIN_PREVENTED``;
        * ``token < live grant token`` → ``SUPERSEDED_FENCING_TOKEN``;
        * live grant expired on the ledger clock → ``EXPIRED_LEASE_TOKEN``;
        * token never issued for this resource → ``UNKNOWN_FENCING_TOKEN``.
        """
        self._ensure_open()
        key = _require_text("resource_key", resource_key)
        token = _require_positive_int("fencing_token", fencing_token)
        digest = _require_hex64("payload_sha256", payload_sha256)
        _require_int("wall_clock_ns", wall_clock_ns)
        _require_int("monotonic_ns", monotonic_ns)
        with self._immediate_tx() as conn:
            now = self._mono_now()
            fence = conn.execute(
                "SELECT high_watermark_token FROM storage_fences WHERE resource_key = ?",
                (key,),
            ).fetchone()
            high_watermark = 0 if fence is None else int(fence["high_watermark_token"])
            if token <= high_watermark:
                raise StaleFencingTokenError(
                    ABA_SPLIT_BRAIN_PREVENTED,
                    f"token {token} <= storage high-watermark {high_watermark} for {key!r}",
                )
            grant = self._token_row(conn, token)
            if grant is None or grant.resource_key != key:
                raise UnknownFencingTokenError(f"token {token} was never issued for {key!r}")
            if not self.verify_grant_seal(grant):
                raise LeaseSealMismatchError(f"token {token} failed HMAC verification")
            resource = conn.execute(
                "SELECT high_watermark_token FROM lease_resources WHERE resource_key = ?",
                (key,),
            ).fetchone()
            live_token = 0 if resource is None else int(resource["high_watermark_token"])
            if token < live_token:
                raise StaleFencingTokenError(
                    "SUPERSEDED_FENCING_TOKEN",
                    f"token {token} was superseded by live grant {live_token} for {key!r}",
                )
            live_expiry = self._effective_expiry(conn, grant)
            if now >= live_expiry:
                raise StaleFencingTokenError(
                    "EXPIRED_LEASE_TOKEN",
                    f"token {token} expired at monotonic ns {live_expiry}, ledger now {now}",
                )
            lamport = self._tick_lamport(conn, grant.owner_host_id, key)
            self._record_host_clock(
                conn,
                host_id=grant.owner_host_id,
                wall_clock_ns=wall_clock_ns,
                monotonic_ns=monotonic_ns,
                lamport=lamport,
            )
            conn.execute(
                "INSERT INTO storage_fences"
                " (resource_key, high_watermark_token, payload_sha256, committed_ns, lamport_clock)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(resource_key) DO UPDATE SET high_watermark_token = "
                "excluded.high_watermark_token,"
                " payload_sha256 = excluded.payload_sha256, committed_ns = excluded.committed_ns,"
                " lamport_clock = excluded.lamport_clock",
                (key, token, digest, now, lamport),
            )
            receipt_fields = {
                "v": _SEAL_VERSION,
                "resource_key": key,
                "committed_token": token,
                "previous_high_watermark": high_watermark,
                "epoch_id": grant.epoch_id,
                "payload_sha256": digest,
                "committed_ns": now,
                "lamport_clock": lamport,
            }
            receipt = FenceCommitReceipt(
                resource_key=key,
                committed_token=token,
                previous_high_watermark=high_watermark,
                epoch_id=grant.epoch_id,
                payload_sha256=digest,
                committed_ns=now,
                lamport_clock=lamport,
                hmac_seal=self.seal(receipt_fields),
            )
            conn.execute(
                "INSERT INTO storage_fence_commits"
                " (resource_key, fencing_token, payload_sha256, committed_ns, lamport_clock, "
                "hmac_seal)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    key,
                    token,
                    digest,
                    now,
                    lamport,
                    receipt.hmac_seal,
                ),
            )
            return receipt

    def _effective_expiry(self, conn: sqlite3.Connection, grant: LeaseGrant) -> int:
        """The live expiry of ``grant``: its own, shortened by a voluntary release."""
        row = conn.execute(
            "SELECT expires_at_ns FROM lease_resources WHERE resource_key = ?"
            " AND high_watermark_token = ?",
            (grant.resource_key, grant.fencing_token),
        ).fetchone()
        if row is None:
            return grant.expires_at_ns
        return min(grant.expires_at_ns, int(row["expires_at_ns"]))

    def _token_row(self, conn: sqlite3.Connection, token: int) -> LeaseGrant | None:
        row = conn.execute(
            "SELECT resource_key, fencing_token, epoch_id, owner_host_id, acquired_ns,"
            " lease_duration_ns, expires_at_ns, lamport_clock, disposition, hmac_seal"
            " FROM lease_tokens WHERE fencing_token = ?",
            (token,),
        ).fetchone()
        if row is None:
            return None
        return self._row_to_grant(row, str(row["disposition"]))
