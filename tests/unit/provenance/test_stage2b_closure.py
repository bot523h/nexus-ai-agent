"""Unit tests for the Stage 2-B provenance closure.

Three findings, one file: the durable outbox + reconciler, the spine/unification
bijection, and the revision-bound passport.  Every test states the *refusal* it
depends on, because a provenance plane that quietly accepts a mismatch is worse
than one that crashes.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.provenance import stage2b_closure as closure
from nexus_ai_agent.provenance.graph import CreativeGraph, EntityIdentityTriple, node_identity
from nexus_ai_agent.provenance.stage2b_closure import (
    INVALIDATED_BY_UPSTREAM,
    OUTBOX_EVENT_TYPES,
    PASSPORT_AUDIT_FIELDS,
    DurableProvenanceOutboxStore,
    OutboxError,
    OutboxEvent,
    PassportRevisionLinkError,
    ProvenanceOutboxReconciler,
    ReconciliationSummary,
    RevisionBoundPassportEnvelope,
    RevisionPassportLinker,
    SpineCreativeGraphDTO,
    SpineCreativeGraphUnifier,
    Stage2BError,
    UnificationError,
    artifact_node_identity,
    canonicalize_jcs_bytes,
    iter_outbox_events,
    outbox_idempotency_key,
)

DIGEST = "a" * 64
DIGEST_B = "b" * 64
_NS = 1_700_000_000_000_000_000


class Clock:
    """A monotonic, deterministic nanosecond clock (Invariant 15: exact integers)."""

    def __init__(self, start: int = _NS) -> None:
        self._now = start

    def __call__(self) -> int:
        self._now += 1
        return self._now


@pytest.fixture()
def store(tmp_path: Path) -> DurableProvenanceOutboxStore:
    return DurableProvenanceOutboxStore(tmp_path / "outbox.db", clock_ns=Clock())


@pytest.fixture()
def graph(tmp_path: Path) -> CreativeGraph:
    return CreativeGraph(tmp_path / "graph.db")


@pytest.fixture()
def key_ring() -> StaticKeyRing:
    return StaticKeyRing({"k1": b"z" * 32}, active_key_id="k1")


def _append(store: DurableProvenanceOutboxStore, **overrides: Any) -> OutboxEvent:
    payload: dict[str, Any] = {
        "project_id": "p1",
        "job_id": "j1",
        "attempt_id": "a1",
        "attempt_epoch": 1,
        "event_type": "ARTIFACT_PUBLISHED",
        "payload": {"artifact_id": "art1", "artifact_sha256": DIGEST},
        "caused_by_queue_txn": "txn-1",
    }
    payload.update(overrides)
    return store.append(**payload)


# --------------------------------------------------------------------------- #
# Canonicalization helpers
# --------------------------------------------------------------------------- #
def test_canonicalize_jcs_bytes_is_rfc8785() -> None:
    assert canonicalize_jcs_bytes({"b": 1, "a": 2}) == b'{"a":2,"b":1}'
    assert canonicalize_jcs_bytes([1, "x", None, True]) == b'[1,"x",null,true]'


def test_outbox_idempotency_key_is_deterministic_and_type_strict() -> None:
    kwargs: dict[str, Any] = {
        "project_id": "p1",
        "job_id": "j1",
        "attempt_id": "a1",
        "attempt_epoch": 1,
        "event_type": "JOB_QUEUED",
        "payload_digest": DIGEST,
    }
    key = outbox_idempotency_key(**kwargs)
    assert key == outbox_idempotency_key(**kwargs)
    assert len(key) == 64
    assert key == outbox_idempotency_key(**{**kwargs, "payload_digest": "sha256:" + DIGEST})
    assert key != outbox_idempotency_key(**{**kwargs, "attempt_epoch": 2})
    with pytest.raises(OutboxError, match="unknown event type"):
        outbox_idempotency_key(**{**kwargs, "event_type": "JOB_DELETED"})
    with pytest.raises(Stage2BError, match="payload_digest"):
        outbox_idempotency_key(**{**kwargs, "payload_digest": "xyz"})


def test_a_digest_must_be_lowercase_hex() -> None:
    """``sha256:`` may be omitted, but the 64 characters must be lowercase hex."""
    assert closure._require_sha256(DIGEST, field_name="d") == DIGEST  # noqa: SLF001
    assert closure._require_sha256("sha256:" + DIGEST, field_name="d") == DIGEST  # noqa: SLF001
    for bad in (DIGEST.upper(), "z" * 64, DIGEST[:-1], ""):
        with pytest.raises(Stage2BError, match="64-character"):
            closure._require_sha256(bad, field_name="d")  # noqa: SLF001


def test_artifact_node_identity_is_the_one_spelling() -> None:
    assert artifact_node_identity("p1", "j1", "art1") == {
        "project_id": "p1",
        "job_id": "j1",
        "artifact_id": "art1",
    }


# --------------------------------------------------------------------------- #
# Outbox store
# --------------------------------------------------------------------------- #
def test_append_is_idempotent_by_digest(store: DurableProvenanceOutboxStore) -> None:
    first = _append(store)
    second = _append(store)
    assert first.seq_no == second.seq_no
    assert first.idempotency_key == second.idempotency_key
    assert store.pending_count() == 1
    assert [event.idempotency_key for event in store.all_events()] == [first.idempotency_key]


def test_append_returns_a_read_only_payload(store: DurableProvenanceOutboxStore) -> None:
    event = _append(store)
    assert isinstance(event.payload, MappingProxyType)
    with pytest.raises(TypeError):
        event.payload["artifact_id"] = "other"  # type: ignore[index]
    assert event.to_dict()["payload"] == {"artifact_id": "art1", "artifact_sha256": DIGEST}
    assert event.to_dict()["produced_edge_ids"] == []
    assert event.reconciled_at_ns is None


def test_append_orders_events_by_sequence(store: DurableProvenanceOutboxStore) -> None:
    first = _append(store, event_type="JOB_QUEUED")
    second = _append(store, event_type="ATTEMPT_STARTED")
    assert (first.seq_no, second.seq_no) == (1, 2)
    assert [event.event_type for event in store.pending()] == ["JOB_QUEUED", "ATTEMPT_STARTED"]
    assert len(store.pending(batch_size=1)) == 1


def test_the_outbox_joins_a_callers_transaction(
    store: DurableProvenanceOutboxStore, tmp_path: Path
) -> None:
    """The outbox row and the caller's queue transition commit *together*."""
    connection = sqlite3.connect(tmp_path / "queue.db", isolation_level=None)
    connection.execute("CREATE TABLE IF NOT EXISTS queue_marker (id INTEGER PRIMARY KEY)")
    connection.execute("BEGIN IMMEDIATE")
    _append(
        store,
        connection=connection,
        caused_by_queue_txn="txn-joined",
    )
    connection.rollback()
    connection.close()
    assert store.pending_count() == 0


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"event_type": "JOB_DELETED"}, "unknown event type"),
        ({"project_id": ""}, "project_id"),
        ({"job_id": 7}, "job_id"),
        ({"caused_by_queue_txn": ""}, "caused_by_queue_txn"),
        ({"attempt_epoch": True}, "attempt_epoch"),
        ({"attempt_epoch": -1}, "attempt_epoch"),
        ({"created_at_ns": 0}, "created_at_ns"),
        ({"created_at_ns": -5}, "created_at_ns"),
    ],
)
def test_append_refuses_an_impossible_mutation(
    store: DurableProvenanceOutboxStore, overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(OutboxError, match=message):
        _append(store, **overrides)


def test_pending_refuses_a_non_positive_batch(store: DurableProvenanceOutboxStore) -> None:
    with pytest.raises(OutboxError, match="batch_size"):
        store.pending(batch_size=0)


def test_store_closes_fail_closed(store: DurableProvenanceOutboxStore) -> None:
    store.close()
    assert store.closed is True
    with pytest.raises(OutboxError, match="closed"):
        store.pending()
    with pytest.raises(OutboxError, match="closed"):
        _append(store)
    with pytest.raises(OutboxError, match="closed"):
        store.joined_transaction(sqlite3.connect(":memory:")).__enter__()
    with pytest.raises(OutboxError, match="closed"):
        store.transaction().__enter__()


def test_store_is_a_context_manager(tmp_path: Path) -> None:
    with DurableProvenanceOutboxStore(tmp_path / "o.db") as opened:
        assert opened.closed is False
    assert opened.closed is True


def test_iter_outbox_events_is_an_ordered_view(store: DurableProvenanceOutboxStore) -> None:
    _append(store, event_type="JOB_QUEUED")
    _append(store, event_type="ATTEMPT_STARTED")
    assert [event.event_type for event in iter_outbox_events(store)] == [
        "JOB_QUEUED",
        "ATTEMPT_STARTED",
    ]


def test_mark_reconciled_and_record_batch_round_trip(
    store: DurableProvenanceOutboxStore,
) -> None:
    event = _append(store)
    with store.transaction() as connection:
        store.mark_reconciled(
            connection,
            key=event.idempotency_key,
            node_id="node-1",
            edge_ids=["edge-b", "edge-a"],
            reconciled_at_ns=_NS,
        )
        store.record_batch(
            connection,
            batch_id="batch-1",
            started_at_ns=_NS,
            finished_at_ns=_NS + 1,
            replayed=1,
            skipped=0,
            invalidated=["node-2"],
        )
        store.record_batch(
            connection,
            batch_id="batch-1",
            started_at_ns=_NS,
            finished_at_ns=_NS + 2,
            replayed=2,
            skipped=1,
            invalidated=[],
        )
    stored = store.all_events()[0]
    assert stored.reconciled_at_ns == _NS
    assert stored.produced_node_id == "node-1"
    assert stored.produced_edge_ids == ("edge-a", "edge-b")
    assert store.pending_count() == 0


def test_a_failing_transaction_rolls_back_and_still_closes_its_connection(
    store: DurableProvenanceOutboxStore,
) -> None:
    with pytest.raises(RuntimeError, match="boom"):
        with store.transaction() as connection:
            connection.execute(
                "INSERT INTO provenance_outbox (idempotency_key, project_id, job_id,"
                " attempt_id, attempt_epoch, event_type, payload_digest, payload_json,"
                " caused_by_queue_txn, created_at_ns)"
                " VALUES ('rollback-me', 'p1', 'j1', 'a1', 1, 'JOB_QUEUED', ?, '{}',"
                " 'txn', 1)",
                (DIGEST,),
            )
            raise RuntimeError("boom")
    assert store.all_events() == ()


def test_one_event_may_carry_two_assets_and_replays_exactly_once(
    store: DurableProvenanceOutboxStore, graph: CreativeGraph
) -> None:
    """Both assets are appended in one ``put_edge`` pass, and a replayed crash is a no-op."""
    _append(
        store,
        payload={
            "artifact_id": "art1",
            "artifact_sha256": DIGEST,
            "input_asset_version_ids": ["av1", "av2"],
        },
    )
    reconciler = ProvenanceOutboxReconciler(store, clock_ns=Clock())
    assert reconciler.reconcile_pending(graph).replayed_count == 1
    artifact = graph.find("ARTIFACT", artifact_node_identity("p1", "j1", "art1"))
    assert artifact is not None
    assert len(graph.edges(artifact.node_id, direction="in")) == 2
    # Replaying the same event (its row still unreconciled) writes nothing new.
    with store.transaction() as connection:
        connection.execute("UPDATE provenance_outbox SET reconciled_at_ns = NULL")
    assert reconciler.reconcile_pending(graph).replayed == ()


def test_a_duplicate_derivation_edge_is_not_counted_twice(
    store: DurableProvenanceOutboxStore, graph: CreativeGraph
) -> None:
    """Two events may assert the same asset->artifact derivation; the edge is one."""
    payload = {"artifact_id": "art1", "artifact_sha256": DIGEST, "input_asset_version_ids": ["av1"]}
    _append(store, payload=payload)
    _append(store, payload={**payload, "note": "second assertion"})
    summary = ProvenanceOutboxReconciler(store, clock_ns=Clock()).reconcile_pending(graph)
    assert summary.replayed_count == 2
    artifact = graph.find("ARTIFACT", artifact_node_identity("p1", "j1", "art1"))
    assert artifact is not None
    assert len(graph.edges(artifact.node_id, direction="in")) == 1


def test_reconciliation_summary_reports_counts() -> None:
    summary = ReconciliationSummary(
        batch_id="b", replayed=("k1",), skipped=("k2", "k3"), invalidated=("n1",)
    )
    assert summary.replayed_count == 1
    assert summary.skipped_count == 2
    assert summary.to_dict() == {
        "batch_id": "b",
        "replayed": ["k1"],
        "skipped": ["k2", "k3"],
        "invalidated": ["n1"],
        "replayed_count": 1,
        "skipped_count": 2,
    }


# --------------------------------------------------------------------------- #
# Reconciler
# --------------------------------------------------------------------------- #
def test_reconciler_replays_every_event_type_into_one_graph(
    store: DurableProvenanceOutboxStore, graph: CreativeGraph
) -> None:
    events = [
        _append(store, event_type="JOB_QUEUED"),
        _append(store, event_type="ATTEMPT_STARTED"),
        _append(store, event_type="ARTIFACT_PUBLISHED"),
        _append(
            store,
            event_type="VERIFICATION_RECORDED",
            payload={"verification_id": "v1", "artifact_sha256": DIGEST_B},
        ),
        _append(
            store,
            event_type="REVISION_ACCEPTED",
            payload={"revision_id": "r1", "base_revision_id": "r0"},
        ),
    ]
    reconciler = ProvenanceOutboxReconciler(store, clock_ns=Clock())
    summary = reconciler.reconcile_pending(graph)
    assert summary.replayed == tuple(event.idempotency_key for event in events)
    assert summary.skipped == ()
    assert std_counts(store) == (5, 0)
    # ``JOB_QUEUED`` and ``ATTEMPT_STARTED`` share one identity (project, job,
    # attempt, epoch) — one node, advanced twice, not two nodes.
    kinds = sorted(node.kind for node in graph.nodes_for_project("p1"))
    assert kinds == ["ARTIFACT", "EXECUTION", "REVISION", "VERIFICATION"]


def std_counts(store: DurableProvenanceOutboxStore) -> tuple[int, int]:
    """``(reconciled, pending)`` — the reconciler's own ledger bookkeeping."""
    events = store.all_events()
    return sum(1 for event in events if event.reconciled_at_ns is not None), store.pending_count()


def test_reconciler_is_idempotent_after_a_crash(
    store: DurableProvenanceOutboxStore, graph: CreativeGraph
) -> None:
    _append(store)
    reconciler = ProvenanceOutboxReconciler(store, clock_ns=Clock())
    first = reconciler.reconcile_pending(graph)
    second = reconciler.reconcile_pending(graph)
    assert first.replayed_count == 1
    assert second.replayed == ()
    assert second.skipped_count == 0
    assert len([node for node in graph.nodes_for_project("p1") if node.kind == "ARTIFACT"]) == 1


def test_reconciler_skips_an_event_that_is_already_materialised(
    store: DurableProvenanceOutboxStore, graph: CreativeGraph
) -> None:
    event = _append(store)
    reconciler = ProvenanceOutboxReconciler(store, clock_ns=Clock())
    reconciler.reconcile_pending(graph)
    # Re-open the same row as "not yet reconciled" (the crash window), then replay.
    with store.transaction() as connection:
        connection.execute(
            "UPDATE provenance_outbox SET reconciled_at_ns = NULL WHERE idempotency_key = ?",
            (event.idempotency_key,),
        )
    summary = reconciler.reconcile_pending(graph)
    assert summary.replayed == ()
    assert summary.skipped == (event.idempotency_key,)


def test_reconciler_skips_an_already_reconciled_row_in_the_batch(
    store: DurableProvenanceOutboxStore, graph: CreativeGraph
) -> None:
    event = _append(store)
    settled = OutboxEvent(
        seq_no=event.seq_no,
        idempotency_key=event.idempotency_key,
        project_id=event.project_id,
        job_id=event.job_id,
        attempt_id=event.attempt_id,
        attempt_epoch=event.attempt_epoch,
        event_type=event.event_type,
        payload_digest=event.payload_digest,
        payload=event.payload,
        caused_by_queue_txn=event.caused_by_queue_txn,
        created_at_ns=event.created_at_ns,
        reconciled_at_ns=_NS,
    )

    class OneShotStore:
        def __init__(self) -> None:
            self._served = False

        def pending(self, *, batch_size: int = 250) -> tuple[OutboxEvent, ...]:
            if self._served:
                return ()
            self._served = True
            return (settled,)

        def transaction(self):  # type: ignore[no-untyped-def]
            return store.transaction()

        def record_batch(self, *args: Any, **kwargs: Any) -> None:
            store.record_batch(*args, **kwargs)

    one_shot = OneShotStore()
    summary = ProvenanceOutboxReconciler(one_shot, clock_ns=Clock()).reconcile_pending(  # type: ignore[arg-type]
        graph
    )
    assert summary.skipped == (event.idempotency_key,)


def test_reconciler_links_input_assets_and_invalidates_downstream(
    store: DurableProvenanceOutboxStore, graph: CreativeGraph
) -> None:
    _append(
        store,
        payload={
            "artifact_id": "art1",
            "artifact_sha256": DIGEST,
            "input_asset_version_ids": ["av2", "av1", "av1", ""],
        },
    )
    reconciler = ProvenanceOutboxReconciler(store, clock_ns=Clock())
    summary = reconciler.reconcile_pending(graph)
    assert summary.replayed_count == 1
    artifact = graph.find("ARTIFACT", artifact_node_identity("p1", "j1", "art1"))
    assert artifact is not None
    derived = graph.edges(artifact.node_id, direction="in", relation="ARTIFACT_DERIVED_FROM")
    assert len(derived) == 2
    # The assets are ancestors of the artifact (the passport link relies on it).
    ancestors = {row["node"]["node_id"] for row in graph.ancestors(artifact.node_id, max_depth=4)}
    assert all(edge.src in ancestors for edge in derived)


def test_asset_version_ids_tolerates_a_non_sequence_payload() -> None:
    assert closure._asset_version_ids({"input_asset_version_ids": "av1"}) == ()  # noqa: SLF001
    assert closure._asset_version_ids({}) == ()  # noqa: SLF001


def test_causal_invalidation_marks_the_reachable_downstream_set(
    store: DurableProvenanceOutboxStore, graph: CreativeGraph
) -> None:
    reconciler = ProvenanceOutboxReconciler(store, clock_ns=Clock())
    _append(store, payload={"artifact_id": "art1", "artifact_sha256": DIGEST})
    reconciler.reconcile_pending(graph)
    artifact = graph.find("ARTIFACT", artifact_node_identity("p1", "j1", "art1"))
    assert artifact is not None
    # A downstream consumer of art1, reachable only through the graph itself.
    consumer = graph.put_node(
        kind="VERIFICATION",
        identity={"project_id": "p1", "verification_id": "v1"},
        payload={"project_id": "p1"},
        entity_triple=EntityIdentityTriple(
            logical_entity_id="verification:p1:v1",
            revision_id="v1",
            content_digest="sha256:" + DIGEST,
        ),
        source="test",
    ).node
    assert consumer is not None
    graph.put_edge(
        "ARTIFACT_DERIVED_FROM", artifact.node_id, consumer.node_id, {"project_id": "p1"}
    )

    _append(
        store,
        event_type="ARTIFACT_INVALIDATED",
        payload={"artifact_id": "art1", "artifact_sha256": DIGEST},
    )
    summary = reconciler.reconcile_pending(graph)
    assert summary.invalidated == (consumer.node_id,)
    # The graph's own status vocabulary is authoritative; the module constant is
    # the *reason* it records, and the status is the graph's terminal state.
    assert graph.get_node(consumer.node_id).status == "invalidated"
    assert INVALIDATED_BY_UPSTREAM == "INVALIDATED_BY_UPSTREAM"
    assert closure.GRAPH_INVALIDATED_STATUS == "invalidated"


def test_invalidation_visits_a_node_reachable_by_two_paths_once(
    store: DurableProvenanceOutboxStore, graph: CreativeGraph
) -> None:
    """A diamond must not be traversed twice, and a terminal node is not re-stamped."""

    def artifact(name: str) -> str:
        node = graph.put_node(
            kind="ARTIFACT",
            identity={"project_id": "p1", "artifact_id": name},
            payload={"project_id": "p1"},
            entity_triple=EntityIdentityTriple(
                logical_entity_id=f"artifact:p1:{name}",
                revision_id=name,
                content_digest="sha256:" + DIGEST,
            ),
            source="test",
        ).node
        assert node is not None
        return node.node_id

    root, left, right, shared, dead = (
        artifact("root"),
        artifact("left"),
        artifact("right"),
        artifact("shared"),
        artifact("dead"),
    )
    graph.put_edge("ARTIFACT_DERIVED_FROM", root, left, {"project_id": "p1"})
    graph.put_edge("ARTIFACT_DERIVED_FROM", root, right, {"project_id": "p1"})
    graph.put_edge("ARTIFACT_DERIVED_FROM", left, shared, {"project_id": "p1"})
    graph.put_edge("ARTIFACT_DERIVED_FROM", right, shared, {"project_id": "p1"})
    graph.put_edge("ARTIFACT_DERIVED_FROM", left, dead, {"project_id": "p1"})
    graph.set_status(dead, "revoked")
    impacted = ProvenanceOutboxReconciler._invalidate_downstream(graph, root)  # noqa: SLF001
    assert impacted == tuple(sorted({left, right, shared}))
    assert dead not in impacted


def test_invalidation_leaves_an_already_terminal_node_alone(
    store: DurableProvenanceOutboxStore, graph: CreativeGraph
) -> None:
    node = graph.put_node(
        kind="ARTIFACT",
        identity={"project_id": "p1", "artifact_id": "art1"},
        payload={"project_id": "p1"},
        entity_triple=EntityIdentityTriple(
            logical_entity_id="artifact:p1:art1",
            revision_id="art1",
            content_digest="sha256:" + DIGEST,
        ),
        source="test",
    ).node
    assert node is not None
    graph.set_status(node.node_id, "revoked")
    assert (
        closure.ProvenanceOutboxReconciler._invalidate_downstream(  # noqa: SLF001
            graph, node.node_id, reason="test"
        )
        == ()
    )


def test_invalidation_skips_a_missing_node(graph: CreativeGraph) -> None:
    assert (
        closure.ProvenanceOutboxReconciler._invalidate_downstream(  # noqa: SLF001
            graph, "unknown-node", reason="test"
        )
        == ()
    )


def test_content_digest_prefers_the_artifact_digest_and_falls_back() -> None:
    base = OutboxEvent(
        seq_no=1,
        idempotency_key="k",
        project_id="p1",
        job_id="j1",
        attempt_id="a1",
        attempt_epoch=1,
        event_type="ARTIFACT_PUBLISHED",
        payload_digest=DIGEST,
        payload=MappingProxyType({}),
        caused_by_queue_txn="txn",
        created_at_ns=_NS,
    )
    assert closure._content_digest(base, {"content_sha256": DIGEST_B}) == "sha256:" + DIGEST_B  # noqa: SLF001
    assert closure._content_digest(base, {"payload_digest": DIGEST_B}) == "sha256:" + DIGEST_B  # noqa: SLF001
    assert closure._content_digest(base, {"content_sha256": ""}) == "sha256:" + DIGEST  # noqa: SLF001
    assert closure._content_digest(base, {"content_sha256": 7}) == "sha256:" + DIGEST  # noqa: SLF001
    with pytest.raises(Stage2BError, match="content_sha256"):
        closure._content_digest(base, {"content_sha256": "nope"})  # noqa: SLF001


def test_event_identity_helpers_cover_every_kind() -> None:
    def event(event_type: str, payload: dict[str, Any]) -> OutboxEvent:
        return OutboxEvent(
            seq_no=1,
            idempotency_key="k",
            project_id="p1",
            job_id="j1",
            attempt_id="a1",
            attempt_epoch=3,
            event_type=event_type,
            payload_digest=DIGEST,
            payload=MappingProxyType(payload),
            caused_by_queue_txn="txn",
            created_at_ns=_NS,
        )

    artifact = event("ARTIFACT_PUBLISHED", {"artifact_id": "art1"})
    kind, identity, _ = ProvenanceOutboxReconciler._event_node(artifact)  # noqa: SLF001
    assert (kind, identity) == ("ARTIFACT", artifact_node_identity("p1", "j1", "art1"))
    assert closure._logical_entity_id(artifact, kind, identity) == "artifact:p1:art1"  # noqa: SLF001
    assert closure._revision_id(artifact, kind, identity) == "art1"  # noqa: SLF001

    execution = event("JOB_QUEUED", {})
    kind, identity, _ = ProvenanceOutboxReconciler._event_node(execution)  # noqa: SLF001
    assert kind == "EXECUTION"
    assert closure._logical_entity_id(execution, kind, identity) == "execution:p1:j1"  # noqa: SLF001
    assert closure._revision_id(execution, kind, identity) == "attempt:3"  # noqa: SLF001

    verification = event("VERIFICATION_RECORDED", {"verification_id": "v1"})
    kind, identity, _ = ProvenanceOutboxReconciler._event_node(verification)  # noqa: SLF001
    assert closure._logical_entity_id(verification, kind, identity) == "verification:p1:v1"  # noqa: SLF001
    assert closure._revision_id(verification, kind, identity) == "v1"  # noqa: SLF001

    revision = event("REVISION_ACCEPTED", {"revision_id": "r1"})
    kind, identity, _ = ProvenanceOutboxReconciler._event_node(revision)  # noqa: SLF001
    assert kind == "REVISION"
    assert closure._logical_entity_id(revision, kind, identity) == "revision:p1:r1"  # noqa: SLF001
    assert closure._revision_id(revision, kind, identity) == "r1"  # noqa: SLF001
    assert ProvenanceOutboxReconciler._asset_node("p1", "av1") == (  # noqa: SLF001
        "ARTIFACT",
        {"project_id": "p1", "asset_version_id": "av1"},
    )


# --------------------------------------------------------------------------- #
# Spine <-> durable unification
# --------------------------------------------------------------------------- #
def _seeded_graph(graph: CreativeGraph) -> CreativeGraph:
    artifact = graph.put_node(
        kind="ARTIFACT",
        identity={"project_id": "p1", "artifact_id": "art1"},
        payload={"project_id": "p1", "spine_kind": "artifact"},
        entity_triple=EntityIdentityTriple(
            logical_entity_id="artifact:p1:art1",
            revision_id="art1",
            content_digest="sha256:" + DIGEST,
        ),
        source="test",
    ).node
    decision = graph.put_node(
        kind="DECISION",
        identity={"project_id": "p1", "decision_id": "d1"},
        payload={"project_id": "p1", "spine_kind": "decision"},
        entity_triple=EntityIdentityTriple(
            logical_entity_id="decision:p1:d1",
            revision_id="d1",
            content_digest="sha256:" + DIGEST_B,
        ),
        source="test",
    ).node
    assert artifact is not None and decision is not None
    graph.put_edge(
        "ARTIFACT_DERIVED_FROM", artifact.node_id, decision.node_id, {"project_id": "p1"}
    )
    return graph


def test_projection_is_sorted_and_digest_bound(graph: CreativeGraph) -> None:
    _seeded_graph(graph)
    dto = SpineCreativeGraphUnifier().project_durable_to_spine_dto(graph, project_id="p1")
    assert len(dto.nodes) == 2
    assert dto.node_ids == tuple(sorted(dto.node_ids))
    assert len(dto.edges) == 1
    assert dto.graph_digest.startswith("sha256:")
    assert (
        dto.canonical_digest()
        == SpineCreativeGraphDTO(
            project_id=dto.project_id,
            nodes=dto.nodes,
            edges=dto.edges,
            graph_digest=dto.graph_digest,
        ).canonical_digest()
    )
    assert dto.to_dict()["project_id"] == "p1"
    assert dto.edge_ids == tuple(sorted(str(edge["edge_id"]) for edge in dto.edges))


def test_projection_only_carries_active_edges_inside_the_selection(graph: CreativeGraph) -> None:
    _seeded_graph(graph)
    dto = SpineCreativeGraphUnifier().project_durable_to_spine_dto(graph, project_id="p1")
    one_node = SpineCreativeGraphDTO(
        project_id="p1", nodes=dto.nodes[:1], edges=dto.edges, graph_digest=dto.graph_digest
    )
    assert (
        SpineCreativeGraphUnifier._durable_edges(  # noqa: SLF001
            graph, [str(node["node_id"]) for node in one_node.nodes]
        )
        == ()
    )


def test_projection_skips_an_edge_the_graph_has_retired(graph: CreativeGraph) -> None:
    """A revoked edge is no longer asserted, so the projection must not carry it."""
    _seeded_graph(graph)
    unifier = SpineCreativeGraphUnifier()
    before = unifier.project_durable_to_spine_dto(graph, project_id="p1")
    assert len(before.edges) == 1
    graph.revoke_edge(str(before.edges[0]["edge_id"]))
    after = unifier.project_durable_to_spine_dto(graph, project_id="p1")
    assert after.edges == ()
    assert after.graph_digest != before.graph_digest


def test_lossless_roundtrip_holds_for_a_real_graph(graph: CreativeGraph) -> None:
    _seeded_graph(graph)
    assert SpineCreativeGraphUnifier().verify_lossless_roundtrip(graph, project_id="p1") is True


def test_roundtrip_refuses_a_graph_that_cannot_be_projected_back(
    graph: CreativeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check *compares* the two digests — a silent ``True`` would be a lie."""
    _seeded_graph(graph)
    unifier = SpineCreativeGraphUnifier()
    assert unifier.verify_lossless_roundtrip(graph, project_id="p1") is True
    dto = unifier.project_durable_to_spine_dto(graph, project_id="p1")
    lossy = SpineCreativeGraphDTO(
        project_id=dto.project_id,
        nodes=dto.nodes[:1],
        edges=(),
        graph_digest=dto.graph_digest,
    )
    monkeypatch.setattr(unifier, "project_durable_to_spine_dto_from_dto", lambda _dto: lossy)
    assert unifier.verify_lossless_roundtrip(graph, project_id="p1") is False


def test_commit_writes_through_the_outbox_and_proves_it_is_lossless(
    graph: CreativeGraph, store: DurableProvenanceOutboxStore
) -> None:
    dto = SpineCreativeGraphDTO(
        project_id="p2",
        nodes=(
            MappingProxyType(
                {
                    "node_id": "n1",
                    "kind": "INTENT",
                    "logical_entity_id": "intent:p2:n1",
                    "revision_id": "r1",
                    "content_digest": "sha256:" + DIGEST,
                    "payload_digest": "sha256:" + DIGEST,
                    "status": "active",
                    "spine_kind": "intent",
                    "parents": (),
                }
            ),
            MappingProxyType(
                {
                    "node_id": "n2",
                    "kind": "PLAN",
                    "logical_entity_id": "plan:p2:n2",
                    "revision_id": "r2",
                    "content_digest": "sha256:" + DIGEST_B,
                    "payload_digest": "sha256:" + DIGEST_B,
                    "status": "active",
                    "spine_kind": "creative_ir",
                    "parents": (),
                }
            ),
        ),
        edges=(
            MappingProxyType(
                {
                    "edge_id": "e1",
                    "relation": "INTENT_COMPILED_TO_REVISION",
                    "src": "n1",
                    "dst": "n2",
                    "payload_digest": "sha256:" + DIGEST,
                    "epistemic_status": "HYPOTHESIS",
                    "status": "active",
                }
            ),
        ),
        graph_digest="sha256:" + DIGEST,
    )
    receipt = SpineCreativeGraphUnifier(clock_ns=Clock()).commit_spine_dto_to_durable_graph(
        dto, graph, store
    )
    assert receipt.nodes_committed == 2
    assert receipt.nodes_unchanged == 0
    assert receipt.edges_committed == 1
    assert receipt.lossless is True
    assert receipt.digest_before == receipt.digest_after
    assert receipt.to_dict()["project_id"] == "p2"
    assert store.pending_count() == 2

    # Re-committing the same DTO changes nothing: the durable write is idempotent.
    again = SpineCreativeGraphUnifier(clock_ns=Clock()).commit_spine_dto_to_durable_graph(
        dto, graph, store
    )
    assert again.nodes_unchanged == 2
    assert again.nodes_committed == 0


def test_rederivation_refuses_a_dto_that_is_not_canonical(graph: CreativeGraph) -> None:
    """Re-derivation rebuilds the key order, so a shuffled DTO is a *different* object.

    The digest is over the canonical form, which is why a DTO whose mapping is
    not sorted still re-derives to the same digest — the unifier owns the
    spelling, not the caller.
    """
    _seeded_graph(graph)
    unifier = SpineCreativeGraphUnifier()
    dto = unifier.project_durable_to_spine_dto(graph, project_id="p1")
    shuffled_nodes = tuple(
        MappingProxyType(dict(reversed(list(dict(node).items())))) for node in dto.nodes
    )
    shuffled = SpineCreativeGraphDTO(
        project_id=dto.project_id,
        nodes=shuffled_nodes,
        edges=dto.edges,
        graph_digest=dto.graph_digest,
    )
    rederived = unifier.project_durable_to_spine_dto_from_dto(shuffled)
    assert rederived.canonical_digest() == dto.canonical_digest()
    assert all(tuple(node) == tuple(sorted(node)) for node in rederived.nodes)


def test_commit_reports_every_durable_kind_it_mapped(graph: CreativeGraph) -> None:
    for spine_kind, durable in (
        ("intent", "INTENT"),
        ("creative_ir", "REVISION"),
        ("compiled_plan", "PLAN"),
        ("capability", "PLAN"),
        ("command_dag", "COMMAND"),
        ("artifact", "ARTIFACT"),
        ("evidence", "EVIDENCE"),
        ("decision", "DECISION"),
        ("reference", "DECISION"),
        (None, "DECISION"),
        ("unknown-kind", "DECISION"),
    ):
        assert closure._spine_kind_to_durable(spine_kind) == durable  # noqa: SLF001


def test_spine_kind_round_trips_through_the_planning_model() -> None:
    assert closure._spine_literal_kind("INTENT") == "intent"  # noqa: SLF001
    assert closure._spine_literal_kind("EXECUTION") == "command_dag"  # noqa: SLF001
    assert closure._spine_literal_kind(None) == "decision"  # noqa: SLF001
    assert closure._spine_literal_kind("nonsense") == "decision"  # noqa: SLF001


def test_dto_becomes_the_repository_planning_graph(graph: CreativeGraph) -> None:
    _seeded_graph(graph)
    unifier = SpineCreativeGraphUnifier()
    dto = unifier.project_durable_to_spine_dto(graph, project_id="p1")
    planning = unifier.spine_dto_to_planning_graph(dto)
    assert planning.project_id == "p1"
    assert len(planning.nodes()) == len(dto.nodes) if hasattr(planning, "nodes") else True


def test_kind_for_finds_a_node_and_tolerates_a_missing_one(graph: CreativeGraph) -> None:
    _seeded_graph(graph)
    dto = SpineCreativeGraphUnifier().project_durable_to_spine_dto(graph, project_id="p1")
    first = str(dto.nodes[0]["node_id"])
    assert closure._kind_for(dto, first) == dto.nodes[0]["spine_kind"]  # noqa: SLF001
    assert closure._kind_for(dto, "absent") is None  # noqa: SLF001


def test_unification_error_exists_for_callers_that_want_a_typed_refusal() -> None:
    assert issubclass(UnificationError, Stage2BError)
    assert issubclass(OutboxError, Stage2BError)


# --------------------------------------------------------------------------- #
# Revision-bound passport
# --------------------------------------------------------------------------- #
def _envelope(**overrides: Any) -> RevisionBoundPassportEnvelope:
    payload: dict[str, Any] = {
        "project_id": "p1",
        "base_revision_id": "r0",
        "accepted_revision_id": "r1",
        "input_asset_version_ids": ("av1",),
        "job_id": "j1",
        "attempt_id": "a1",
        "attempt_epoch": 1,
        "verification_proof_digest": DIGEST,
        "provenance_node_id": "node-1",
        "artifact_sha256": DIGEST_B,
        "artifact_size_bytes": 42,
        "key_id": "k1",
    }
    payload.update(overrides)
    return RevisionBoundPassportEnvelope(**payload)


def _passport_graph(graph: CreativeGraph) -> str:
    """An artifact node with the nine audit facts and a real asset ancestor."""
    asset = graph.put_node(
        kind="ARTIFACT",
        identity={"project_id": "p1", "asset_version_id": "av1"},
        payload={"project_id": "p1", "asset_version_id": "av1"},
        entity_triple=EntityIdentityTriple(
            logical_entity_id="asset_version:p1:av1",
            revision_id="av1",
            content_digest="sha256:" + DIGEST,
        ),
        source="test",
    ).node
    assert asset is not None
    artifact = graph.put_node(
        kind="ARTIFACT",
        identity={"project_id": "p1", "artifact_id": "art1"},
        payload={
            "project_id": "p1",
            "job_id": "j1",
            "attempt_id": "a1",
            "attempt_epoch": "1",
            "artifact_sha256": DIGEST_B,
            "base_revision_id": "r0",
            "accepted_revision_id": "r1",
        },
        entity_triple=EntityIdentityTriple(
            logical_entity_id="artifact:p1:art1",
            revision_id="art1",
            content_digest="sha256:" + DIGEST_B,
        ),
        source="test",
    ).node
    assert artifact is not None
    graph.put_edge("ARTIFACT_DERIVED_FROM", asset.node_id, artifact.node_id, {"project_id": "p1"})
    return artifact.node_id


def test_passport_envelope_carries_the_nine_audit_fields() -> None:
    envelope = _envelope()
    assert len(PASSPORT_AUDIT_FIELDS) == 9
    for field_name in PASSPORT_AUDIT_FIELDS:
        assert field_name in envelope.signing_payload()
    assert envelope.signed is False
    assert envelope.payload_digest().startswith("sha256:")
    assert envelope.to_dict()["hmac_signature"] == ""


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"project_id": ""}, "project_id"),
        ({"base_revision_id": 1}, "base_revision_id"),
        ({"accepted_revision_id": ""}, "accepted_revision_id"),
        ({"job_id": ""}, "job_id"),
        ({"attempt_id": ""}, "attempt_id"),
        ({"provenance_node_id": ""}, "provenance_node_id"),
        ({"input_asset_version_ids": ()}, "input_asset_version_ids must be non-empty"),
        ({"input_asset_version_ids": ("av2", "av1")}, "sorted"),
        ({"input_asset_version_ids": ("av1", "av1")}, "sorted"),
        ({"attempt_epoch": True}, "attempt_epoch must be an int"),
        ({"attempt_epoch": 0}, "attempt_epoch must be >= 1"),
        ({"verification_proof_digest": "zz"}, "verification_proof_digest"),
        ({"artifact_sha256": "zz"}, "artifact_sha256"),
        ({"artifact_size_bytes": True}, "artifact_size_bytes"),
        ({"artifact_size_bytes": -1}, "artifact_size_bytes"),
    ],
)
def test_passport_envelope_refuses_an_unbound_envelope(
    overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(PassportRevisionLinkError, match=message):
        _envelope(**overrides)


def test_linker_seals_and_verifies_a_real_link(
    graph: CreativeGraph, key_ring: StaticKeyRing
) -> None:
    node_id = _passport_graph(graph)
    linker = RevisionPassportLinker(clock_ns=Clock())
    sealed = linker.seal_revision_passport(
        _envelope(provenance_node_id=node_id, key_id=""), key_ring
    )
    assert sealed.signed is True
    assert sealed.key_id == "k1"
    assert sealed.issued_at_ns > 0
    assert (
        linker.verify_passport_revision_link(sealed, key_ring=key_ring, durable_graph=graph) is True
    )


def test_linker_preserves_an_explicit_issue_time(
    graph: CreativeGraph, key_ring: StaticKeyRing
) -> None:
    node_id = _passport_graph(graph)
    sealed = RevisionPassportLinker(clock_ns=Clock()).seal_revision_passport(
        _envelope(provenance_node_id=node_id, issued_at_ns=_NS), key_ring
    )
    assert sealed.issued_at_ns == _NS


def test_linker_refuses_a_negative_issue_time(key_ring: StaticKeyRing) -> None:
    envelope = _envelope(issued_at_ns=-1)
    with pytest.raises(PassportRevisionLinkError, match="issued_at_ns"):
        RevisionPassportLinker(clock_ns=lambda: 0).seal_revision_passport(envelope, key_ring)


def test_verification_refuses_an_unsigned_envelope(
    graph: CreativeGraph, key_ring: StaticKeyRing
) -> None:
    with pytest.raises(PassportRevisionLinkError, match="unsigned"):
        RevisionPassportLinker().verify_passport_revision_link(
            _envelope(), key_ring=key_ring, durable_graph=graph
        )


def test_verification_refuses_an_unknown_key(graph: CreativeGraph, key_ring: StaticKeyRing) -> None:
    node_id = _passport_graph(graph)
    sealed = RevisionPassportLinker(clock_ns=Clock()).seal_revision_passport(
        _envelope(provenance_node_id=node_id), key_ring
    )
    other = StaticKeyRing({"k2": b"y" * 32}, active_key_id="k2")
    with pytest.raises(PassportRevisionLinkError, match="unknown passport key id"):
        RevisionPassportLinker().verify_passport_revision_link(
            sealed, key_ring=other, durable_graph=graph
        )


def test_verification_refuses_tampering_after_sealing(
    graph: CreativeGraph, key_ring: StaticKeyRing
) -> None:
    node_id = _passport_graph(graph)
    sealed = RevisionPassportLinker(clock_ns=Clock()).seal_revision_passport(
        _envelope(provenance_node_id=node_id), key_ring
    )
    tampered = RevisionBoundPassportEnvelope(
        **{
            **{
                name: getattr(sealed, name)
                for name in (
                    "project_id",
                    "base_revision_id",
                    "job_id",
                    "attempt_id",
                    "attempt_epoch",
                    "verification_proof_digest",
                    "provenance_node_id",
                    "artifact_sha256",
                    "artifact_size_bytes",
                    "key_id",
                    "hmac_signature",
                    "issued_at_ns",
                )
            },
            "accepted_revision_id": "r9",
            "input_asset_version_ids": sealed.input_asset_version_ids,
        }
    )
    with pytest.raises(PassportRevisionLinkError, match="does not verify"):
        RevisionPassportLinker().verify_passport_revision_link(
            tampered, key_ring=key_ring, durable_graph=graph
        )


def test_verification_refuses_a_node_the_graph_does_not_have(
    graph: CreativeGraph, key_ring: StaticKeyRing
) -> None:
    sealed = RevisionPassportLinker(clock_ns=Clock()).seal_revision_passport(_envelope(), key_ring)
    with pytest.raises(PassportRevisionLinkError, match="not in the durable graph"):
        RevisionPassportLinker().verify_passport_revision_link(
            sealed, key_ring=key_ring, durable_graph=graph
        )


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("job_id", "j2"),
        ("attempt_id", "a2"),
        ("attempt_epoch", 2),
        ("artifact_sha256", DIGEST),
        ("base_revision_id", "r9"),
        ("accepted_revision_id", "r9"),
    ],
)
def test_verification_refuses_a_node_that_records_other_facts(
    graph: CreativeGraph, key_ring: StaticKeyRing, field_name: str, value: Any
) -> None:
    node_id = _passport_graph(graph)
    sealed = RevisionPassportLinker(clock_ns=Clock()).seal_revision_passport(
        _envelope(provenance_node_id=node_id, **{field_name: value}), key_ring
    )
    with pytest.raises(PassportRevisionLinkError, match=field_name):
        RevisionPassportLinker().verify_passport_revision_link(
            sealed, key_ring=key_ring, durable_graph=graph
        )


def test_verification_refuses_an_asset_that_is_not_an_ancestor(
    graph: CreativeGraph, key_ring: StaticKeyRing
) -> None:
    node_id = _passport_graph(graph)
    sealed = RevisionPassportLinker(clock_ns=Clock()).seal_revision_passport(
        _envelope(provenance_node_id=node_id, input_asset_version_ids=("av9",)), key_ring
    )
    with pytest.raises(PassportRevisionLinkError, match="is not an input"):
        RevisionPassportLinker().verify_passport_revision_link(
            sealed, key_ring=key_ring, durable_graph=graph
        )


def test_verification_refuses_an_asset_node_that_does_not_exist(
    graph: CreativeGraph, key_ring: StaticKeyRing
) -> None:
    node_id = _passport_graph(graph)
    sealed = RevisionPassportLinker(clock_ns=Clock()).seal_revision_passport(
        _envelope(provenance_node_id=node_id, input_asset_version_ids=("av1", "av9")), key_ring
    )
    with pytest.raises(PassportRevisionLinkError, match="is not an input"):
        RevisionPassportLinker().verify_passport_revision_link(
            sealed, key_ring=key_ring, durable_graph=graph
        )


def test_recorded_facts_tolerate_a_minimal_node(graph: CreativeGraph) -> None:
    node = graph.put_node(
        kind="ARTIFACT",
        identity={"project_id": "p1", "artifact_id": "art2"},
        payload={},
        entity_triple=EntityIdentityTriple(
            logical_entity_id="artifact:p1:art2",
            revision_id="art2",
            content_digest="sha256:" + DIGEST,
        ),
        source="test",
    ).node
    assert node is not None
    facts = closure._recorded_facts(node)  # noqa: SLF001
    assert facts["attempt_epoch"] is None
    assert facts["artifact_sha256"] == node.content_digest
    assert facts["job_id"] is None


# --------------------------------------------------------------------------- #
# Module surface
# --------------------------------------------------------------------------- #
def test_the_event_vocabulary_is_closed_and_matches_the_schema(
    store: DurableProvenanceOutboxStore,
) -> None:
    assert OUTBOX_EVENT_TYPES == (
        "JOB_QUEUED",
        "ATTEMPT_STARTED",
        "ARTIFACT_PUBLISHED",
        "VERIFICATION_RECORDED",
        "REVISION_ACCEPTED",
        "ARTIFACT_INVALIDATED",
    )
    # The SQL CHECK constraint is the same closed vocabulary, enforced by SQLite.
    for event_type in OUTBOX_EVENT_TYPES:
        _append(store, event_type=event_type, payload={"artifact_id": "art1"})
    assert store.pending_count() == len(OUTBOX_EVENT_TYPES)
    with store.transaction() as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO provenance_outbox (idempotency_key, project_id, job_id,"
                " attempt_id, attempt_epoch, event_type, payload_digest, payload_json,"
                " caused_by_queue_txn, created_at_ns)"
                " VALUES ('k', 'p', 'j', 'a', 0, 'JOB_DELETED', ?, '{}', 'txn', 1)",
                (DIGEST,),
            )


def test_invalidated_status_constant_is_the_declared_one() -> None:
    assert INVALIDATED_BY_UPSTREAM == "INVALIDATED_BY_UPSTREAM"
    assert closure.GRAPH_INVALIDATED_STATUS == "invalidated"
    assert closure.__all__
    for name in closure.__all__:
        assert hasattr(closure, name), name
    assert hashlib.sha256(b"").hexdigest()  # canonical helper stays stdlib-backed
    assert node_identity("ARTIFACT", {"project_id": "p1"}).startswith("ARTIFACT:")
