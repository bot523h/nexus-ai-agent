"""Unit tests for the lineage reconciler (Wave 4)."""

from __future__ import annotations

import time

import pytest

from nexus_ai_agent.memory.lineage_reconciler import (
    LineageNode,
    LineageReconciler,
    compute_node_digest,
)


def _node(
    node_id: str, parents: tuple[str, ...] = (), timestamp: float = 1000.0, session: str = "s1"
) -> LineageNode:
    return LineageNode(
        node_id=node_id,
        parents=parents,
        digest=compute_node_digest(node_id, parents, timestamp, session),
        timestamp=timestamp,
        session_id=session,
    )


class TestLineageReconciler:
    def test_consistent_chain(self) -> None:
        reconciler = LineageReconciler()
        report = reconciler.reconcile([_node("a", (), 1000.0), _node("b", ("a",), 1001.0)])
        assert report.is_consistent
        assert report.total_nodes == 2
        assert report.orphan_nodes == ()
        assert report.clock_skew_inversions == ()
        assert report.digest_mismatches == ()
        assert len(report.signature) == 64

    def test_orphan_detection(self) -> None:
        report = LineageReconciler().reconcile([_node("b", ("missing",), 1001.0)])
        assert report.orphan_nodes == ("b",)
        assert not report.is_consistent

    def test_clock_skew_inversion(self) -> None:
        report = LineageReconciler().reconcile([_node("a", (), 1005.0), _node("b", ("a",), 1000.0)])
        assert report.clock_skew_inversions == (("b", "a"),)
        assert not report.is_consistent

    def test_digest_mismatch(self) -> None:
        node = LineageNode("a", (), "0" * 64, 1000.0, "s1")
        report = LineageReconciler().reconcile([node])
        assert report.digest_mismatches == ("a",)
        assert not report.is_consistent

    def test_thousand_nodes_under_100ms(self) -> None:
        nodes = [_node("n0", (), 1000.0)]
        for i in range(1, 1000):
            nodes.append(_node(f"n{i}", (f"n{i - 1}",), 1000.0 + i))
        start = time.perf_counter()
        report = LineageReconciler().reconcile(nodes)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        assert report.is_consistent
        assert elapsed_ms < 100.0

    def test_validation(self) -> None:
        reconciler = LineageReconciler()
        with pytest.raises(ValueError):
            reconciler.reconcile([_node("a")], signing_key=b"")
        with pytest.raises(ValueError):
            reconciler.reconcile([_node("a")], signing_key="key")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            reconciler.reconcile(["x"])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            reconciler.reconcile([_node("a"), _node("a")])

    def test_node_validation(self) -> None:
        with pytest.raises(ValueError):
            LineageNode("", (), "0" * 64, 1000.0, "s1")
        with pytest.raises(TypeError):
            LineageNode("a", ["x"], "0" * 64, 1000.0, "s1")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            LineageNode("a", (), "short", 1000.0, "s1")
        with pytest.raises(ValueError):
            LineageNode("a", (), "z" * 64, 1000.0, "s1")
        with pytest.raises(TypeError):
            LineageNode("a", (), "0" * 64, True, "s1")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            LineageNode("a", (), "0" * 64, 1000.0, "")

    def test_signature_deterministic(self) -> None:
        nodes = [_node("a", (), 1000.0)]
        first = LineageReconciler().reconcile(nodes)
        second = LineageReconciler().reconcile(nodes)
        assert first.signature == second.signature
