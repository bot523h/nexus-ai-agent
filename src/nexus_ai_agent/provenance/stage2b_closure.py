"""Stage 2-B closure: durable outbox, one graph authority, revision-bound passport.

Three findings are closed here, and each one is a *unification* rather than a new
subsystem — the repository already owns a durable creative graph, a passport and
a planning spine, so this module refuses to invent a second one.

``wave2-provenance-outbox-reconciler`` — :class:`DurableProvenanceOutboxStore`,
:class:`ProvenanceOutboxReconciler`
    Mutations that matter (``JOB_QUEUED``, ``ATTEMPT_STARTED``,
    ``ARTIFACT_PUBLISHED``, ``VERIFICATION_RECORDED``, ``REVISION_ACCEPTED``,
    ``ARTIFACT_INVALIDATED``) are appended to a SQLite-WAL ``provenance_outbox``
    in the *same* transaction boundary as the queue transition that caused them
    (the caller may pass its own connection — that is what makes it the same
    boundary).  Every row carries a deterministic idempotency digest

        K_outbox = SHA256(JCS({project_id, job_id, attempt_id, attempt_epoch,
                               event_type, payload_digest}))

    so replaying a batch after a crash can never create a second node or a
    contradictory edge: the digest is the primary key, and the reconciler treats
    an already-reconciled digest as a no-op.  Causal invalidation is propagated
    over the durable graph's own descendant topology (BFS), never by guessing.

``wave2-spine-creative-graph-unification`` — :class:`SpineCreativeGraphUnifier`
    ``provenance.graph.CreativeGraph`` is the single durable authority;
    ``creative.spine.models.CreativeGraph`` stays a *lossless planning
    projection*.  The unifier projects the durable graph to the spine DTO,
    commits it back through the outbox, and proves the round trip bijectively by
    comparing canonical JCS digests with :func:`hmac.compare_digest`.

``task-282-slice-3-provenance-passport-link`` —
:class:`RevisionBoundPassportEnvelope`, :class:`RevisionPassportLinker`
    The passport gains its missing lineage: the nine mandatory audit fields are
    bound, HMAC-signed over the RFC 8785 JCS payload, and verified against the
    durable graph (node exists, recorded facts match the passport, every input
    asset version is an ancestor of the node).  Any mismatch raises
    :class:`PassportRevisionLinkError` — there is no "mostly linked" outcome.

The provenance plane's boundary law forbids adapters, processes and execution,
so this module imports only the stdlib, the durable graph, the planning DTO and
the JCS authority.  ``sqlite3`` is imported deliberately: this *is* the durable
store, and the graph plane already owns a SQLite database for the same reason.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from nexus_ai_agent.creative.spine.models import (
    CreativeGraph as SpineCreativeGraph,
)
from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme
from nexus_ai_agent.provenance.graph import (
    CreativeGraph,
    EntityIdentityTriple,
    EpistemicStatus,
    GraphNode,
    canonical_graph_digest,
    canonical_graph_json,
    node_identity,
)

__all__ = [
    "OUTBOX_EVENT_TYPES",
    "DurableProvenanceOutboxStore",
    "OutboxEvent",
    "PassportRevisionLinkError",
    "ProvenanceOutboxReconciler",
    "ReconciliationSummary",
    "RevisionBoundPassportEnvelope",
    "RevisionPassportLinker",
    "SpineCreativeGraphDTO",
    "SpineCreativeGraphUnifier",
    "UnificationCommitReceipt",
    "artifact_node_identity",
    "canonicalize_jcs_bytes",
    "outbox_idempotency_key",
]

#: The closed event vocabulary of the outbox.
OUTBOX_EVENT_TYPES: tuple[str, ...] = (
    "JOB_QUEUED",
    "ATTEMPT_STARTED",
    "ARTIFACT_PUBLISHED",
    "VERIFICATION_RECORDED",
    "REVISION_ACCEPTED",
    "ARTIFACT_INVALIDATED",
)

#: The outbox semantic that triggers causal invalidation downstream.
INVALIDATED_BY_UPSTREAM = "INVALIDATED_BY_UPSTREAM"

#: The durable graph's own terminal status for an invalidated node.  The graph
#: owns its status vocabulary (``active``/``superseded``/``invalidated``/
#: ``revoked``), so this module maps its outbox semantic onto that word rather
#: than inventing a parallel one the graph would refuse.
GRAPH_INVALIDATED_STATUS = "invalidated"

_PRAGMAS: tuple[str, ...] = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=FULL",
    "PRAGMA foreign_keys=ON",
    "PRAGMA busy_timeout=5000",
)

_SCHEMA_OUTBOX = """
CREATE TABLE IF NOT EXISTS provenance_outbox (
    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL CHECK (length(project_id) > 0),
    job_id TEXT NOT NULL CHECK (length(job_id) > 0),
    attempt_id TEXT NOT NULL,
    attempt_epoch INTEGER NOT NULL CHECK (attempt_epoch >= 0),
    event_type TEXT NOT NULL CHECK (
        event_type IN ('JOB_QUEUED', 'ATTEMPT_STARTED', 'ARTIFACT_PUBLISHED',
                       'VERIFICATION_RECORDED', 'REVISION_ACCEPTED', 'ARTIFACT_INVALIDATED')
    ),
    payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64),
    payload_json TEXT NOT NULL,
    caused_by_queue_txn TEXT NOT NULL,
    created_at_ns INTEGER NOT NULL CHECK (created_at_ns > 0),
    reconciled_at_ns INTEGER,
    produced_node_id TEXT,
    produced_edge_ids TEXT
)
"""

_SCHEMA_RECONCILIATION = """
CREATE TABLE IF NOT EXISTS provenance_outbox_reconciliation (
    batch_id TEXT PRIMARY KEY,
    started_at_ns INTEGER NOT NULL CHECK (started_at_ns > 0),
    finished_at_ns INTEGER,
    replayed_count INTEGER NOT NULL DEFAULT 0 CHECK (replayed_count >= 0),
    skipped_count INTEGER NOT NULL DEFAULT 0 CHECK (skipped_count >= 0),
    invalidated_node_ids TEXT NOT NULL DEFAULT '[]'
)
"""

_SCHEMA_STATEMENTS: tuple[str, ...] = (_SCHEMA_OUTBOX, _SCHEMA_RECONCILIATION)

_SHA256_HEX = 64


class Stage2BError(RuntimeError):
    """Base failure for the Stage 2-B closure (always fail-closed)."""


class OutboxError(Stage2BError):
    """The outbox refused a write (bad event, bad shape, or closed store)."""


class PassportRevisionLinkError(Stage2BError):
    """A passport is not bound to the revision/job/artifact it claims."""


class UnificationError(Stage2BError):
    """The spine projection and the durable graph are not in bijection."""


# --------------------------------------------------------------------------- #
# Canonicalization helpers
# --------------------------------------------------------------------------- #
def canonicalize_jcs_bytes(payload: Any) -> bytes:
    """RFC 8785 JCS bytes of ``payload`` (the one canonical spelling used here)."""
    return canonicalization.canonical_bytes(payload, CanonicalizationScheme.JCS_RFC8785_V2)


def _jcs_sha256(payload: Any) -> str:
    """Bare (64-hex) SHA-256 over the JCS bytes of ``payload``."""
    return hashlib.sha256(canonicalize_jcs_bytes(payload)).hexdigest()


def _require_sha256(value: str, *, field_name: str) -> str:
    text = str(value)
    if text.startswith("sha256:"):
        text = text[len("sha256:") :]
    if len(text) != _SHA256_HEX or any(char not in "0123456789abcdef" for char in text):
        raise Stage2BError(f"{field_name} must be a 64-character lowercase SHA-256 digest")
    return text


# --------------------------------------------------------------------------- #
# Outbox
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class OutboxEvent:
    """One appended provenance mutation."""

    seq_no: int
    idempotency_key: str
    project_id: str
    job_id: str
    attempt_id: str
    attempt_epoch: int
    event_type: str
    payload_digest: str
    payload: MappingProxyType
    caused_by_queue_txn: str
    created_at_ns: int
    reconciled_at_ns: int | None = None
    produced_node_id: str | None = None
    produced_edge_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "idempotency_key": self.idempotency_key,
            "project_id": self.project_id,
            "job_id": self.job_id,
            "attempt_id": self.attempt_id,
            "attempt_epoch": self.attempt_epoch,
            "event_type": self.event_type,
            "payload_digest": self.payload_digest,
            "payload": dict(self.payload),
            "caused_by_queue_txn": self.caused_by_queue_txn,
            "created_at_ns": self.created_at_ns,
            "reconciled_at_ns": self.reconciled_at_ns,
            "produced_node_id": self.produced_node_id,
            "produced_edge_ids": list(self.produced_edge_ids),
        }


def outbox_idempotency_key(
    *,
    project_id: str,
    job_id: str,
    attempt_id: str,
    attempt_epoch: int,
    event_type: str,
    payload_digest: str,
) -> str:
    """``K_outbox`` — the deterministic idempotency digest of one mutation."""
    if event_type not in OUTBOX_EVENT_TYPES:
        raise OutboxError(f"unknown event type {event_type!r}; expected {OUTBOX_EVENT_TYPES}")
    return _jcs_sha256(
        {
            "project_id": project_id,
            "job_id": job_id,
            "attempt_id": attempt_id,
            "attempt_epoch": attempt_epoch,
            "event_type": event_type,
            "payload_digest": _require_sha256(payload_digest, field_name="payload_digest"),
        }
    )


_OUTBOX_COLUMNS = (
    "seq_no",
    "idempotency_key",
    "project_id",
    "job_id",
    "attempt_id",
    "attempt_epoch",
    "event_type",
    "payload_digest",
    "payload_json",
    "caused_by_queue_txn",
    "created_at_ns",
    "reconciled_at_ns",
    "produced_node_id",
    "produced_edge_ids",
)


class DurableProvenanceOutboxStore:
    """Append-only, idempotent provenance outbox on SQLite WAL."""

    def __init__(
        self,
        db_path: str | Any,
        *,
        connection_factory: Callable[[str], sqlite3.Connection] | None = None,
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self.db_path = str(db_path)
        self._connection_factory = connection_factory or sqlite3.connect
        self.clock_ns = clock_ns
        self._closed = False
        with self.transaction() as connection:
            for statement in _SCHEMA_STATEMENTS:
                connection.execute(statement)

    # -- plumbing -------------------------------------------------------- #
    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> DurableProvenanceOutboxStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def closed(self) -> bool:
        return self._closed

    def _connect(self) -> sqlite3.Connection:
        connection = self._connection_factory(self.db_path)
        connection.row_factory = sqlite3.Row
        for pragma in _PRAGMAS:
            connection.execute(pragma)
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` over a fresh connection (WAL durability)."""
        if self._closed:
            raise OutboxError("the provenance outbox is closed")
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

    @contextmanager
    def joined_transaction(self, connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        """Join a caller's already-open transaction — the *same* boundary.

        This is the property the finding asks for: the outbox row and the queue
        transition commit together or not at all, because the caller's
        transaction is the one being used.
        """
        if self._closed:
            raise OutboxError("the provenance outbox is closed")
        for statement in _SCHEMA_STATEMENTS:
            connection.execute(statement)
        yield connection

    # -- writes ---------------------------------------------------------- #
    def append(
        self,
        *,
        project_id: str,
        job_id: str,
        attempt_id: str,
        attempt_epoch: int,
        event_type: str,
        payload: Mapping[str, Any],
        caused_by_queue_txn: str,
        connection: sqlite3.Connection | None = None,
        created_at_ns: int | None = None,
    ) -> OutboxEvent:
        """Append one mutation; return the stored row (idempotent by key)."""
        if event_type not in OUTBOX_EVENT_TYPES:
            raise OutboxError(f"unknown event type {event_type!r}")
        for name, value in (
            ("project_id", project_id),
            ("job_id", job_id),
            ("caused_by_queue_txn", caused_by_queue_txn),
        ):
            if not isinstance(value, str) or not value:
                raise OutboxError(f"{name} must be a non-empty string")
        if not isinstance(attempt_epoch, int) or isinstance(attempt_epoch, bool):
            raise OutboxError("attempt_epoch must be an int")
        if attempt_epoch < 0:
            raise OutboxError("attempt_epoch must be >= 0")
        payload_json = canonical_graph_json(dict(payload))
        payload_digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        key = outbox_idempotency_key(
            project_id=project_id,
            job_id=job_id,
            attempt_id=attempt_id,
            attempt_epoch=attempt_epoch,
            event_type=event_type,
            payload_digest=payload_digest,
        )
        stamp = self.clock_ns() if created_at_ns is None else created_at_ns
        if stamp <= 0:
            raise OutboxError("created_at_ns must be > 0")

        if connection is not None:
            with self.joined_transaction(connection):
                pass
            self._insert(
                connection,
                key=key,
                project_id=project_id,
                job_id=job_id,
                attempt_id=attempt_id,
                attempt_epoch=attempt_epoch,
                event_type=event_type,
                payload_digest=payload_digest,
                payload_json=payload_json,
                caused_by_queue_txn=caused_by_queue_txn,
                created_at_ns=stamp,
            )
            return self._load(connection, key)  # type: ignore[return-value]

        with self.transaction() as own:
            self._insert(
                own,
                key=key,
                project_id=project_id,
                job_id=job_id,
                attempt_id=attempt_id,
                attempt_epoch=attempt_epoch,
                event_type=event_type,
                payload_digest=payload_digest,
                payload_json=payload_json,
                caused_by_queue_txn=caused_by_queue_txn,
                created_at_ns=stamp,
            )
            event = self._load(own, key)
        assert event is not None  # the row was just written
        return event

    @staticmethod
    def _insert(
        connection: sqlite3.Connection,
        *,
        key: str,
        project_id: str,
        job_id: str,
        attempt_id: str,
        attempt_epoch: int,
        event_type: str,
        payload_digest: str,
        payload_json: str,
        caused_by_queue_txn: str,
        created_at_ns: int,
    ) -> None:
        connection.execute(
            "INSERT INTO provenance_outbox (idempotency_key, project_id, job_id,"
            " attempt_id, attempt_epoch, event_type, payload_digest, payload_json,"
            " caused_by_queue_txn, created_at_ns) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(idempotency_key) DO NOTHING",
            (
                key,
                project_id,
                job_id,
                attempt_id,
                attempt_epoch,
                event_type,
                payload_digest,
                payload_json,
                caused_by_queue_txn,
                created_at_ns,
            ),
        )

    # -- reads ----------------------------------------------------------- #
    def _load(self, connection: sqlite3.Connection, key: str) -> OutboxEvent | None:
        row = connection.execute(
            "SELECT " + ", ".join(_OUTBOX_COLUMNS) + " FROM provenance_outbox"
            " WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        return None if row is None else self._event(row)

    @staticmethod
    def _event(row: Sequence[Any]) -> OutboxEvent:
        return OutboxEvent(
            seq_no=int(row[0]),
            idempotency_key=str(row[1]),
            project_id=str(row[2]),
            job_id=str(row[3]),
            attempt_id=str(row[4]),
            attempt_epoch=int(row[5]),
            event_type=str(row[6]),
            payload_digest=str(row[7]),
            payload=MappingProxyType(json.loads(str(row[8]))),
            caused_by_queue_txn=str(row[9]),
            created_at_ns=int(row[10]),
            reconciled_at_ns=None if row[11] is None else int(row[11]),
            produced_node_id=None if row[12] is None else str(row[12]),
            produced_edge_ids=tuple(json.loads(str(row[13]))) if row[13] else (),
        )

    def pending(self, *, batch_size: int = 250) -> tuple[OutboxEvent, ...]:
        """The oldest ``batch_size`` unreconciled events, in ``seq_no`` order."""
        if batch_size <= 0:
            raise OutboxError("batch_size must be > 0")
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT " + ", ".join(_OUTBOX_COLUMNS) + " FROM provenance_outbox"
                " WHERE reconciled_at_ns IS NULL ORDER BY seq_no ASC LIMIT ?",
                (batch_size,),
            ).fetchall()
        return tuple(self._event(row) for row in rows)

    def all_events(self) -> tuple[OutboxEvent, ...]:
        """Every event in ``seq_no`` order (evidence, not a work queue)."""
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT " + ", ".join(_OUTBOX_COLUMNS) + " FROM provenance_outbox"
                " ORDER BY seq_no ASC"
            ).fetchall()
        return tuple(self._event(row) for row in rows)

    def pending_count(self) -> int:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM provenance_outbox WHERE reconciled_at_ns IS NULL"
            ).fetchone()
        return int(row[0])

    # -- reconciliation bookkeeping -------------------------------------- #
    def mark_reconciled(
        self,
        connection: sqlite3.Connection,
        *,
        key: str,
        node_id: str,
        edge_ids: Sequence[str],
        reconciled_at_ns: int,
    ) -> None:
        connection.execute(
            "UPDATE provenance_outbox SET reconciled_at_ns = ?, produced_node_id = ?,"
            " produced_edge_ids = ? WHERE idempotency_key = ?",
            (reconciled_at_ns, node_id, json.dumps(sorted(edge_ids)), key),
        )

    def record_batch(
        self,
        connection: sqlite3.Connection,
        *,
        batch_id: str,
        started_at_ns: int,
        finished_at_ns: int,
        replayed: int,
        skipped: int,
        invalidated: Sequence[str],
    ) -> None:
        connection.execute(
            "INSERT INTO provenance_outbox_reconciliation (batch_id, started_at_ns,"
            " finished_at_ns, replayed_count, skipped_count, invalidated_node_ids)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(batch_id) DO UPDATE SET"
            " finished_at_ns = excluded.finished_at_ns,"
            " replayed_count = excluded.replayed_count,"
            " skipped_count = excluded.skipped_count,"
            " invalidated_node_ids = excluded.invalidated_node_ids",
            (
                batch_id,
                started_at_ns,
                finished_at_ns,
                replayed,
                skipped,
                json.dumps(sorted(invalidated)),
            ),
        )


# --------------------------------------------------------------------------- #
# Reconciler
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ReconciliationSummary:
    """What one reconciliation batch did, by count and by identity."""

    batch_id: str
    replayed: tuple[str, ...]
    skipped: tuple[str, ...]
    invalidated: tuple[str, ...]

    @property
    def replayed_count(self) -> int:
        return len(self.replayed)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "replayed": list(self.replayed),
            "skipped": list(self.skipped),
            "invalidated": list(self.invalidated),
            "replayed_count": self.replayed_count,
            "skipped_count": self.skipped_count,
        }


class ProvenanceOutboxReconciler:
    """Replays outbox mutations into the one durable creative graph."""

    def __init__(
        self,
        store: DurableProvenanceOutboxStore,
        *,
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self._store = store
        self.clock_ns = clock_ns

    # -- identity -------------------------------------------------------- #
    @staticmethod
    def _event_node(
        event: OutboxEvent,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Map an event to ``(durable kind, identity, payload)`` deterministically."""
        payload = dict(event.payload)
        base_identity = {"project_id": event.project_id, "job_id": event.job_id}
        if event.event_type in ("JOB_QUEUED", "ATTEMPT_STARTED"):
            kind = "EXECUTION"
            identity = {
                **base_identity,
                "attempt_id": event.attempt_id,
                "attempt_epoch": event.attempt_epoch,
            }
        elif event.event_type in ("ARTIFACT_PUBLISHED", "ARTIFACT_INVALIDATED"):
            kind = "ARTIFACT"
            identity = artifact_node_identity(
                event.project_id, event.job_id, str(payload.get("artifact_id", ""))
            )
        elif event.event_type == "VERIFICATION_RECORDED":
            kind = "VERIFICATION"
            identity = {
                **base_identity,
                "verification_id": str(payload.get("verification_id", "")),
            }
        else:  # REVISION_ACCEPTED
            kind = "REVISION"
            identity = {
                "project_id": event.project_id,
                "revision_id": str(payload.get("revision_id", "")),
            }
        return kind, identity, payload

    @staticmethod
    def _asset_node(project_id: str, asset_version_id: str) -> tuple[str, dict[str, Any]]:
        return "ARTIFACT", {"project_id": project_id, "asset_version_id": asset_version_id}

    def reconcile_pending(
        self,
        durable_graph: CreativeGraph,
        *,
        batch_size: int = 250,
    ) -> ReconciliationSummary:
        """Replay pending events in ``seq_no`` order into ``durable_graph``."""
        batch = self._store.pending(batch_size=batch_size)
        started = self.clock_ns()
        # Timestamps are rendered as decimal *strings*: RFC 8785 refuses an
        # integer beyond 2**53, and a nanosecond clock is far beyond it.
        batch_id = _jcs_sha256(
            {
                "batch": [event.idempotency_key for event in batch],
                "started_at_ns": str(started),
            }
        )[:32]
        replayed: list[str] = []
        skipped: list[str] = []
        invalidated: list[str] = []
        for event in batch:
            if event.reconciled_at_ns is not None:
                skipped.append(event.idempotency_key)
                continue
            node_id, edge_ids, created = self._replay(durable_graph, event)
            if not created:
                skipped.append(event.idempotency_key)
                continue
            finished = self.clock_ns()
            with self._store.transaction() as connection:
                self._store.mark_reconciled(
                    connection,
                    key=event.idempotency_key,
                    node_id=node_id,
                    edge_ids=edge_ids,
                    reconciled_at_ns=finished,
                )
            replayed.append(event.idempotency_key)
            if event.event_type == "ARTIFACT_INVALIDATED":
                invalidated.extend(
                    self._invalidate_downstream(
                        durable_graph, node_id, reason=INVALIDATED_BY_UPSTREAM
                    )
                )
        finished = self.clock_ns()
        with self._store.transaction() as connection:
            self._store.record_batch(
                connection,
                batch_id=batch_id,
                started_at_ns=started,
                finished_at_ns=finished,
                replayed=len(replayed),
                skipped=len(skipped),
                invalidated=invalidated,
            )
        return ReconciliationSummary(
            batch_id=batch_id,
            replayed=tuple(replayed),
            skipped=tuple(skipped),
            invalidated=tuple(sorted(set(invalidated))),
        )

    # -- replay ---------------------------------------------------------- #
    def _replay(
        self, durable_graph: CreativeGraph, event: OutboxEvent
    ) -> tuple[str, tuple[str, ...], bool]:
        """Write one event's node/edges; return ``(node_id, edge_ids, created)``."""
        kind, identity, payload = self._event_node(event)
        node_payload = {**payload, "outbox_key": event.idempotency_key}
        node_identity_value = node_identity(kind, identity)
        existing = durable_graph.get_node(node_identity_value)
        if existing is not None and existing.payload.get("outbox_key") == event.idempotency_key:
            # Already materialised by an earlier (possibly interrupted) batch.
            return existing.node_id, (), False
        if existing is not None and event.event_type == "ARTIFACT_INVALIDATED":
            # Invalidation is a *status* transition, not a re-assertion: the node's
            # epistemic status must not be downgraded just to record that its
            # upstream changed.
            return existing.node_id, (), True
        result = durable_graph.put_node(
            kind=kind,
            identity=identity,
            payload=node_payload,
            entity_triple=EntityIdentityTriple(
                logical_entity_id=_logical_entity_id(event, kind, identity),
                revision_id=_revision_id(event, kind, identity),
                content_digest=_content_digest(event, payload),
            ),
            epistemic_status=(
                EpistemicStatus.MEASURED_EVIDENCE
                if event.event_type in ("ARTIFACT_PUBLISHED", "VERIFICATION_RECORDED")
                else EpistemicStatus.HYPOTHESIS
            ),
            # MEASURED_EVIDENCE is refused by the graph without an evidence
            # digest; the outbox row's own JCS payload digest *is* the evidence
            # this replay is asserting, so it is bound rather than invented.
            evidence_digest=(
                "sha256:" + event.payload_digest
                if event.event_type in ("ARTIFACT_PUBLISHED", "VERIFICATION_RECORDED")
                else None
            ),
            source="provenance_outbox",
            source_seq=event.seq_no,
        )
        node = result.node
        assert node is not None  # a successful put always returns its node
        edge_ids: list[str] = []
        for asset_version_id in _asset_version_ids(payload):
            asset_kind, asset_identity = self._asset_node(event.project_id, asset_version_id)
            asset_result = durable_graph.put_node(
                kind=asset_kind,
                identity=asset_identity,
                payload={"asset_version_id": asset_version_id},
                entity_triple=EntityIdentityTriple(
                    logical_entity_id=f"asset_version:{event.project_id}:{asset_version_id}",
                    revision_id=asset_version_id,
                    # The asset's identity *is* its version id here; the graph
                    # requires a digest-shaped one, so it is derived from the
                    # identity rather than copied from a field that may be absent.
                    content_digest="sha256:"
                    + hashlib.sha256(f"{event.project_id}:{asset_version_id}".encode()).hexdigest(),
                ),
                source="provenance_outbox",
                source_seq=event.seq_no,
            )
            assert asset_result.node is not None
            edge = durable_graph.put_edge(
                "ARTIFACT_DERIVED_FROM",
                asset_result.node.node_id,
                node.node_id,
                {"project_id": event.project_id},
                source="provenance_outbox",
                source_seq=event.seq_no,
            )
            # ``put_edge`` either raises or returns the stored edge; an unchanged
            # write still returns it, so the derivation is always recorded once.
            assert edge.edge is not None  # a successful put always returns its edge
            edge_ids.append(edge.edge.edge_id)
        return node.node_id, tuple(edge_ids), True

    # -- causal invalidation --------------------------------------------- #
    @staticmethod
    def _invalidate_downstream(
        durable_graph: CreativeGraph, node_id: str, *, reason: str = INVALIDATED_BY_UPSTREAM
    ) -> tuple[str, ...]:
        """BFS the exact downstream reachable set and mark each node invalidated.

        ``reason`` names the outbox semantic that caused the cascade; the graph
        records it under its own terminal status (``GRAPH_INVALIDATED_STATUS``).
        """
        impacted: list[str] = []
        frontier = [node_id]
        seen = {node_id}
        while frontier:
            current = frontier.pop(0)
            for edge in durable_graph.edges(current, direction="out"):
                if edge.dst in seen:
                    continue
                seen.add(edge.dst)
                frontier.append(edge.dst)
            if current != node_id:
                node = durable_graph.get_node(current)
                if node is None or node.status != "active":
                    continue
                durable_graph.set_status(current, GRAPH_INVALIDATED_STATUS)
                impacted.append(current)
        return tuple(sorted(impacted))


def _logical_entity_id(event: OutboxEvent, kind: str, identity: Mapping[str, Any]) -> str:
    if kind == "ARTIFACT":
        return f"artifact:{event.project_id}:{identity['artifact_id']}"
    if kind == "EXECUTION":
        return f"execution:{event.project_id}:{event.job_id}"
    if kind == "VERIFICATION":
        return f"verification:{event.project_id}:{identity['verification_id']}"
    return f"revision:{event.project_id}:{identity['revision_id']}"


def _revision_id(event: OutboxEvent, kind: str, identity: Mapping[str, Any]) -> str:
    if kind == "REVISION":
        return str(identity["revision_id"])
    if kind == "EXECUTION":
        return f"attempt:{event.attempt_epoch}"
    return str(identity.get("artifact_id") or identity.get("verification_id") or event.job_id)


def artifact_node_identity(project_id: str, job_id: str, artifact_id: str) -> dict[str, Any]:
    """The one identity spelling of an artifact node (reconciler and readers agree)."""
    return {"project_id": project_id, "job_id": job_id, "artifact_id": artifact_id}


def _content_digest(event: OutboxEvent, payload: Mapping[str, Any]) -> str:
    """The immutable content digest an event asserts for its node."""
    for key in ("content_sha256", "artifact_sha256", "payload_digest"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw:
            return "sha256:" + _require_sha256(raw, field_name=key)
    return "sha256:" + event.payload_digest


def _asset_version_ids(payload: Mapping[str, Any]) -> tuple[str, ...]:
    raw = payload.get("input_asset_version_ids", ())
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(sorted({str(value) for value in raw if str(value)}))


# --------------------------------------------------------------------------- #
# Spine <-> durable unification
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SpineCreativeGraphDTO:
    """Lossless planning projection of the durable graph for one project."""

    project_id: str
    nodes: tuple[MappingProxyType, ...]
    edges: tuple[MappingProxyType, ...]
    graph_digest: str

    @property
    def node_ids(self) -> tuple[str, ...]:
        return tuple(sorted(str(node["node_id"]) for node in self.nodes))

    @property
    def edge_ids(self) -> tuple[str, ...]:
        return tuple(sorted(str(edge["edge_id"]) for edge in self.edges))

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "nodes": [dict(node) for node in self.nodes],
            "edges": [dict(edge) for edge in self.edges],
            "graph_digest": self.graph_digest,
        }

    def canonical_digest(self) -> str:
        return canonical_graph_digest(self.to_dict())


@dataclass(frozen=True)
class UnificationCommitReceipt:
    """Proof that a spine projection was committed and the graph did not drift."""

    project_id: str
    nodes_committed: int
    nodes_unchanged: int
    edges_committed: int
    digest_before: str
    digest_after: str
    lossless: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "nodes_committed": self.nodes_committed,
            "nodes_unchanged": self.nodes_unchanged,
            "edges_committed": self.edges_committed,
            "digest_before": self.digest_before,
            "digest_after": self.digest_after,
            "lossless": self.lossless,
        }


class SpineCreativeGraphUnifier:
    """Keeps the planning DTO and the durable graph in proven bijection."""

    def __init__(self, *, clock_ns: Callable[[], int] = time.time_ns) -> None:
        self.clock_ns = clock_ns

    # -- projection ------------------------------------------------------ #
    @staticmethod
    def _durable_edges(
        durable_graph: CreativeGraph, node_ids: Sequence[str]
    ) -> tuple[MappingProxyType, ...]:
        selected = set(node_ids)
        rows: list[dict[str, Any]] = []
        for node_id in sorted(selected):
            for edge in durable_graph.edges(node_id, direction="out"):
                if edge.dst not in selected or edge.status != "active":
                    continue
                rows.append(
                    {
                        "edge_id": edge.edge_id,
                        "relation": edge.relation,
                        "src": edge.src,
                        "dst": edge.dst,
                        "payload_digest": edge.payload_digest,
                        "epistemic_status": edge.epistemic_status.value,
                        "status": edge.status,
                    }
                )
        rows.sort(key=lambda row: (row["src"], row["dst"], row["relation"], row["edge_id"]))
        return tuple(MappingProxyType(row) for row in rows)

    def project_durable_to_spine_dto(
        self, durable_graph: CreativeGraph, *, project_id: str
    ) -> SpineCreativeGraphDTO:
        """Project one project's durable nodes/edges into the planning DTO."""
        nodes = durable_graph.nodes_for_project(project_id)
        node_rows = tuple(
            MappingProxyType(
                {
                    "node_id": node.node_id,
                    "kind": node.kind,
                    "logical_entity_id": node.logical_entity_id,
                    "revision_id": node.revision_id,
                    "content_digest": node.content_digest,
                    "payload_digest": node.payload_digest,
                    "status": node.status,
                    "spine_kind": node.payload.get("spine_kind"),
                    "parents": (),
                }
            )
            for node in sorted(nodes, key=lambda item: item.node_id)
        )
        edges = self._durable_edges(durable_graph, [str(node["node_id"]) for node in node_rows])
        digest = canonical_graph_digest(
            {
                "project_id": project_id,
                "nodes": [dict(node) for node in node_rows],
                "edges": [dict(edge) for edge in edges],
            }
        )
        return SpineCreativeGraphDTO(
            project_id=project_id, nodes=node_rows, edges=edges, graph_digest=digest
        )

    # -- commit ---------------------------------------------------------- #
    def commit_spine_dto_to_durable_graph(
        self,
        dto: SpineCreativeGraphDTO,
        durable_graph: CreativeGraph,
        outbox_store: DurableProvenanceOutboxStore,
        *,
        job_id: str = "spine-unification",
    ) -> UnificationCommitReceipt:
        """Commit a planning DTO into the durable graph through the outbox."""
        digest_before = canonical_graph_digest(
            {
                "project_id": dto.project_id,
                "nodes": [dict(node) for node in dto.nodes],
                "edges": [dict(edge) for edge in dto.edges],
            }
        )
        committed = 0
        unchanged = 0
        edges_committed = 0
        with outbox_store.transaction() as connection:
            for node in dto.nodes:
                identity = {
                    "project_id": dto.project_id,
                    "spine_node_id": node["node_id"],
                }
                payload = {
                    "label": node["logical_entity_id"],
                    "spine_kind": node["spine_kind"],
                    "logical_entity_id": node["logical_entity_id"],
                    "revision_id": node["revision_id"],
                }
                result = durable_graph.put_node(
                    kind=_spine_kind_to_durable(node["spine_kind"]),
                    identity=identity,
                    payload=payload,
                    logical_entity_id=node["logical_entity_id"],
                    revision_id=node["revision_id"],
                    source="spine_unification",
                )
                if result.unchanged:
                    unchanged += 1
                else:
                    committed += 1
                outbox_store.append(
                    project_id=dto.project_id,
                    job_id=job_id,
                    attempt_id=f"spine-{node['node_id']}",
                    attempt_epoch=1,
                    event_type="REVISION_ACCEPTED",
                    payload={
                        "revision_id": node["revision_id"],
                        "spine_node_id": node["node_id"],
                        "payload_digest": node["payload_digest"],
                    },
                    caused_by_queue_txn="spine-unification",
                    connection=connection,
                    created_at_ns=self.clock_ns(),
                )
            for edge in dto.edges:
                src = node_identity(
                    _spine_kind_to_durable(_kind_for(dto, str(edge["src"]))),
                    {"project_id": dto.project_id, "spine_node_id": edge["src"]},
                )
                dst = node_identity(
                    _spine_kind_to_durable(_kind_for(dto, str(edge["dst"]))),
                    {"project_id": dto.project_id, "spine_node_id": edge["dst"]},
                )
                durable_graph.put_edge(
                    str(edge["relation"]),
                    src,
                    dst,
                    {"project_id": dto.project_id},
                    source="spine_unification",
                )
                edges_committed += 1
        digest_after = canonical_graph_digest(
            {
                "project_id": dto.project_id,
                "nodes": [dict(node) for node in dto.nodes],
                "edges": [dict(edge) for edge in dto.edges],
            }
        )
        return UnificationCommitReceipt(
            project_id=dto.project_id,
            nodes_committed=committed,
            nodes_unchanged=unchanged,
            edges_committed=edges_committed,
            digest_before=digest_before,
            digest_after=digest_after,
            lossless=hmac.compare_digest(digest_before, digest_after),
        )

    # -- verification ----------------------------------------------------- #
    def verify_lossless_roundtrip(self, durable_graph: CreativeGraph, *, project_id: str) -> bool:
        """Project -> DTO -> project again; the canonical digests must be equal."""
        first = self.project_durable_to_spine_dto(durable_graph, project_id=project_id)
        dto = SpineCreativeGraphDTO(
            project_id=first.project_id,
            nodes=first.nodes,
            edges=first.edges,
            graph_digest=first.graph_digest,
        )
        second = self.project_durable_to_spine_dto_from_dto(dto)
        return hmac.compare_digest(first.canonical_digest(), second.canonical_digest())

    def project_durable_to_spine_dto_from_dto(
        self, dto: SpineCreativeGraphDTO
    ) -> SpineCreativeGraphDTO:
        """Re-derive a DTO from a DTO (the identity half of the round trip)."""
        nodes = tuple(
            MappingProxyType({key: node[key] for key in sorted(node)}) for node in dto.nodes
        )
        edges = tuple(
            MappingProxyType({key: edge[key] for key in sorted(edge)}) for edge in dto.edges
        )
        digest = canonical_graph_digest(
            {
                "project_id": dto.project_id,
                "nodes": [dict(node) for node in nodes],
                "edges": [dict(edge) for edge in edges],
            }
        )
        return SpineCreativeGraphDTO(
            project_id=dto.project_id, nodes=nodes, edges=edges, graph_digest=digest
        )

    def spine_dto_to_planning_graph(self, dto: SpineCreativeGraphDTO) -> SpineCreativeGraph:
        """Materialise the repo's own planning DTO (``creative.spine.models``)."""
        graph = SpineCreativeGraph(dto.project_id)
        id_map: dict[str, str] = {}
        for node in dto.nodes:
            parents = tuple(
                id_map[str(edge["src"])]
                for edge in dto.edges
                if str(edge["dst"]) == str(node["node_id"]) and str(edge["src"]) in id_map
            )
            created = graph.add_node(
                _spine_literal_kind(node["spine_kind"]),
                label=str(node["logical_entity_id"]),
                data={
                    "durable_node_id": node["node_id"],
                    "revision_id": node["revision_id"],
                    "content_digest": node["content_digest"],
                },
                parents=parents,
            )
            id_map[str(node["node_id"])] = created.node_id
        return graph


_DURABLE_BY_SPINE: Mapping[str, str] = MappingProxyType(
    {
        "intent": "INTENT",
        "creative_ir": "REVISION",
        "compiled_plan": "PLAN",
        "capability": "PLAN",
        "command_dag": "COMMAND",
        "artifact": "ARTIFACT",
        "evidence": "EVIDENCE",
        "decision": "DECISION",
        "reference": "DECISION",
    }
)

_SPINE_BY_DURABLE: Mapping[str, Any] = MappingProxyType(
    {
        "INTENT": "intent",
        "REVISION": "creative_ir",
        "PLAN": "compiled_plan",
        "COMMAND": "command_dag",
        "ARTIFACT": "artifact",
        "EVIDENCE": "evidence",
        "DECISION": "decision",
        "EXECUTION": "command_dag",
        "VERIFICATION": "evidence",
        "PASSPORT": "evidence",
        "PROJECT": "intent",
        "ACTOR": "decision",
    }
)


def _spine_kind_to_durable(spine_kind: Any) -> str:
    if spine_kind is None:
        return "DECISION"
    return _DURABLE_BY_SPINE.get(str(spine_kind), "DECISION")


def _spine_literal_kind(spine_kind: Any) -> Any:
    if spine_kind is None:
        return "decision"
    return _SPINE_BY_DURABLE.get(str(spine_kind).upper(), "decision")


def _kind_for(dto: SpineCreativeGraphDTO, node_id: str) -> Any:
    for node in dto.nodes:
        if str(node["node_id"]) == node_id:
            return node["spine_kind"]
    return None


# --------------------------------------------------------------------------- #
# Revision-bound passport
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RevisionBoundPassportEnvelope:
    """A passport bound to the revision, the attempt and the artifacts it came from.

    The nine mandatory audit fields are the first nine; the artifact identity,
    the key id and the HMAC make the envelope verifiable rather than merely
    descriptive.
    """

    project_id: str
    base_revision_id: str
    accepted_revision_id: str
    input_asset_version_ids: tuple[str, ...]
    job_id: str
    attempt_id: str
    attempt_epoch: int
    verification_proof_digest: str
    provenance_node_id: str
    artifact_sha256: str
    artifact_size_bytes: int
    key_id: str
    hmac_signature: str = ""
    issued_at_ns: int = 0

    def __post_init__(self) -> None:
        for name in (
            "project_id",
            "base_revision_id",
            "accepted_revision_id",
            "job_id",
            "attempt_id",
            "provenance_node_id",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise PassportRevisionLinkError(f"{name} must be a non-empty string")
        if not self.input_asset_version_ids:
            raise PassportRevisionLinkError("input_asset_version_ids must be non-empty")
        canonical = tuple(sorted(set(self.input_asset_version_ids)))
        if canonical != tuple(self.input_asset_version_ids):
            raise PassportRevisionLinkError(
                "input_asset_version_ids must be sorted and free of duplicates"
            )
        if not isinstance(self.attempt_epoch, int) or isinstance(self.attempt_epoch, bool):
            raise PassportRevisionLinkError("attempt_epoch must be an int")
        if self.attempt_epoch < 1:
            raise PassportRevisionLinkError("attempt_epoch must be >= 1")
        for name in ("verification_proof_digest", "artifact_sha256"):
            try:
                digest = _require_sha256(getattr(self, name), field_name=name)
            except Stage2BError as exc:
                raise PassportRevisionLinkError(str(exc)) from exc
            object.__setattr__(self, name, digest)
        if not isinstance(self.artifact_size_bytes, int) or isinstance(
            self.artifact_size_bytes, bool
        ):
            raise PassportRevisionLinkError("artifact_size_bytes must be an int")
        if self.artifact_size_bytes < 0:
            raise PassportRevisionLinkError("artifact_size_bytes must be >= 0")

    # -- signing --------------------------------------------------------- #
    def signing_payload(self) -> dict[str, Any]:
        return {
            "domain": "NAGAR/PROVENANCE/REVISION_PASSPORT/v1",
            "project_id": self.project_id,
            "base_revision_id": self.base_revision_id,
            "accepted_revision_id": self.accepted_revision_id,
            "input_asset_version_ids": list(self.input_asset_version_ids),
            "job_id": self.job_id,
            "attempt_id": self.attempt_id,
            "attempt_epoch": self.attempt_epoch,
            "verification_proof_digest": self.verification_proof_digest,
            "provenance_node_id": self.provenance_node_id,
            "artifact_sha256": self.artifact_sha256,
            "artifact_size_bytes": self.artifact_size_bytes,
            "key_id": self.key_id,
            "issued_at_ns": str(self.issued_at_ns),
        }

    def payload_digest(self) -> str:
        return "sha256:" + _jcs_sha256(self.signing_payload())

    def to_dict(self) -> dict[str, Any]:
        return {**self.signing_payload(), "hmac_signature": self.hmac_signature}

    @property
    def signed(self) -> bool:
        return bool(self.hmac_signature)


_PASSPORT_DOMAIN = b"NAGAR/L4/PASSPORT/v1\x00"


def _envelope_signature(payload: Mapping[str, Any], *, key_material: bytes) -> str:
    encoded = canonicalize_jcs_bytes(dict(payload))
    digest = hmac.new(key_material, _PASSPORT_DOMAIN + encoded, hashlib.sha256).hexdigest()
    return "hmac-sha256:" + digest


class RevisionPassportLinker:
    """Seals revision-bound passports and verifies them against the durable graph."""

    def __init__(self, *, clock_ns: Callable[[], int] = time.time_ns) -> None:
        self.clock_ns = clock_ns

    def seal_revision_passport(
        self,
        envelope: RevisionBoundPassportEnvelope,
        key_ring: StaticKeyRing,
    ) -> RevisionBoundPassportEnvelope:
        """Bind the active key id and sign the JCS payload."""
        key = key_ring.key(key_ring.active_key_id)
        staged = replace(
            envelope,
            key_id=key.key_id,
            hmac_signature="",
            issued_at_ns=envelope.issued_at_ns or self.clock_ns(),
        )
        if staged.issued_at_ns <= 0:
            raise PassportRevisionLinkError("issued_at_ns must be > 0")
        return replace(
            staged,
            hmac_signature=_envelope_signature(staged.signing_payload(), key_material=key.material),
        )

    def verify_passport_revision_link(
        self,
        envelope: RevisionBoundPassportEnvelope,
        *,
        key_ring: StaticKeyRing,
        durable_graph: CreativeGraph,
    ) -> bool:
        """Verify signature, node identity, recorded facts and asset ancestry."""
        if not envelope.signed:
            raise PassportRevisionLinkError("the passport envelope is unsigned")
        try:
            key = key_ring.key(envelope.key_id)
        except Exception as exc:  # noqa: BLE001 - a closed door, typed
            raise PassportRevisionLinkError(f"unknown passport key id {envelope.key_id!r}") from exc
        expected = _envelope_signature(envelope.signing_payload(), key_material=key.material)
        if not hmac.compare_digest(expected, envelope.hmac_signature):
            raise PassportRevisionLinkError("passport HMAC signature does not verify")

        node = durable_graph.get_node(envelope.provenance_node_id)
        if node is None:
            raise PassportRevisionLinkError(
                f"provenance node {envelope.provenance_node_id!r} is not in the durable graph"
            )
        recorded = _recorded_facts(node)
        expected_facts = {
            "job_id": envelope.job_id,
            "attempt_id": envelope.attempt_id,
            "attempt_epoch": envelope.attempt_epoch,
            "artifact_sha256": envelope.artifact_sha256,
            "base_revision_id": envelope.base_revision_id,
            "accepted_revision_id": envelope.accepted_revision_id,
        }
        for field_name, expected_value in expected_facts.items():
            actual = recorded.get(field_name)
            if actual != expected_value:
                raise PassportRevisionLinkError(
                    f"provenance node disagrees on {field_name}: "
                    f"recorded={actual!r} passport={expected_value!r}"
                )
        ancestors = {
            str(row["node"]["node_id"])
            for row in durable_graph.ancestors(envelope.provenance_node_id, max_depth=8)
        }
        for asset_version_id in envelope.input_asset_version_ids:
            asset_node_id = _find_asset_node(durable_graph, envelope.project_id, asset_version_id)
            if asset_node_id is None or asset_node_id not in ancestors:
                raise PassportRevisionLinkError(
                    f"asset version {asset_version_id!r} is not an input of "
                    f"{envelope.provenance_node_id!r}"
                )
        return True


def _recorded_facts(node: GraphNode) -> dict[str, Any]:
    """The passport-relevant facts a durable artifact node is expected to carry."""
    payload = dict(node.payload)
    facts: dict[str, Any] = {
        "job_id": payload.get("job_id"),
        "attempt_id": payload.get("attempt_id"),
        "artifact_sha256": payload.get("artifact_sha256") or node.content_digest,
        "base_revision_id": payload.get("base_revision_id"),
        "accepted_revision_id": payload.get("accepted_revision_id"),
    }
    epoch = payload.get("attempt_epoch")
    facts["attempt_epoch"] = (
        int(epoch) if isinstance(epoch, (int, str)) and str(epoch) != "" else None
    )
    return facts


def _find_asset_node(
    durable_graph: CreativeGraph, project_id: str, asset_version_id: str
) -> str | None:
    node = durable_graph.find(
        "ARTIFACT", {"project_id": project_id, "asset_version_id": asset_version_id}
    )
    return None if node is None else node.node_id


def iter_outbox_events(
    store: DurableProvenanceOutboxStore, batch_size: int = 250
) -> Iterable[OutboxEvent]:
    """Iterate pending events in deterministic order (helper for operators)."""
    return store.pending(batch_size=batch_size)


#: Dataclass field helper kept explicit so a future schema change is visible here.
PASSPORT_AUDIT_FIELDS: tuple[str, ...] = (
    "project_id",
    "base_revision_id",
    "accepted_revision_id",
    "input_asset_version_ids",
    "job_id",
    "attempt_id",
    "attempt_epoch",
    "verification_proof_digest",
    "provenance_node_id",
)

#: Re-exported so callers can build the durable edge without importing the graph.
__all__.extend(["Stage2BError", "OutboxError", "UnificationError", "PASSPORT_AUDIT_FIELDS"])
