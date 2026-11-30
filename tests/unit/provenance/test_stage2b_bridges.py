"""Stage 2-B bridges exposed by the production provenance package.

The durable outbox/reconciler, the spine unifier and the revision passport link
were reachable only from their own tests. These tests prove the *production*
entry points (``provenance.outbox`` / ``provenance.passport``) do the same work
end-to-end against a real durable graph.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.provenance import (
    open_stage2b_outbox,
    reconcile_stage2b_outbox,
    seal_revision_passport,
    verify_revision_passport_link,
    verify_spine_unification,
)
from nexus_ai_agent.provenance.graph import CreativeGraph, EntityIdentityTriple
from nexus_ai_agent.provenance.stage2b_closure import (
    PassportRevisionLinkError,
    RevisionBoundPassportEnvelope,
)

DIGEST = "a" * 64
DIGEST_B = "b" * 64


@pytest.fixture()
def graph(tmp_path: Path) -> CreativeGraph:
    return CreativeGraph(tmp_path / "graph.db")


@pytest.fixture()
def key_ring() -> StaticKeyRing:
    return StaticKeyRing({"k1": b"z" * 32}, active_key_id="k1")


def _append_published(store: Any) -> Any:
    return store.append(
        project_id="p1",
        job_id="j1",
        attempt_id="a1",
        attempt_epoch=1,
        event_type="ARTIFACT_PUBLISHED",
        payload={"artifact_id": "art1", "artifact_sha256": DIGEST},
        caused_by_queue_txn="txn-1",
    )


def test_open_reconcile_and_spine_roundtrip_through_the_package(
    tmp_path: Path, graph: CreativeGraph
) -> None:
    store = open_stage2b_outbox(tmp_path / "outbox.db")
    try:
        _append_published(store)
        assert store.pending_count() == 1

        summary = reconcile_stage2b_outbox(store, graph)
        assert summary.replayed_count == 1
        assert store.pending_count() == 0
    finally:
        store.close()

    artifact = graph.find("ARTIFACT", {"project_id": "p1", "job_id": "j1", "artifact_id": "art1"})
    assert artifact is not None
    assert verify_spine_unification(graph, project_id="p1") is True


def test_reconcile_is_idempotent_through_the_package(tmp_path: Path, graph: CreativeGraph) -> None:
    store = open_stage2b_outbox(tmp_path / "outbox.db")
    try:
        _append_published(store)
        assert reconcile_stage2b_outbox(store, graph).replayed_count == 1
        second = reconcile_stage2b_outbox(store, graph)
        assert second.replayed == ()
        assert second.skipped_count == 0
    finally:
        store.close()


def _passport_graph(graph: CreativeGraph) -> str:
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


def test_passport_is_sealed_and_verified_through_the_package(
    graph: CreativeGraph, key_ring: StaticKeyRing
) -> None:
    node_id = _passport_graph(graph)
    envelope = _envelope(provenance_node_id=node_id, key_id="")
    assert envelope.signed is False

    sealed = seal_revision_passport(envelope, key_ring)
    assert sealed.signed is True
    assert sealed.key_id == "k1"
    assert verify_revision_passport_link(sealed, key_ring=key_ring, durable_graph=graph) is True


def test_passport_link_refuses_a_graph_that_does_not_hold_the_node(
    graph: CreativeGraph, key_ring: StaticKeyRing, tmp_path: Path
) -> None:
    node_id = _passport_graph(graph)
    sealed = seal_revision_passport(_envelope(provenance_node_id=node_id, key_id=""), key_ring)
    empty = CreativeGraph(tmp_path / "empty-graph.db")
    with pytest.raises(PassportRevisionLinkError, match="not in the durable graph"):
        verify_revision_passport_link(sealed, key_ring=key_ring, durable_graph=empty)
