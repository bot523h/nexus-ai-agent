"""Unit tests for the lineage reconciler (Wave 4)."""

from __future__ import annotations

import time

import pytest

from nexus_ai_agent.memory.lineage_reconciler import (
    LineageNode,
    LineageReconciler,
    LineageReconciliationReport,
    compute_node_digest,
)

KEY = b"lineage-test-signing-key-0001"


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
        report = reconciler.reconcile(
            signing_key=KEY, nodes=[_node("a", (), 1000.0), _node("b", ("a",), 1001.0)]
        )
        assert report.is_consistent
        assert report.total_nodes == 2
        assert report.orphan_nodes == ()
        assert report.clock_skew_inversions == ()
        assert report.digest_mismatches == ()
        assert len(report.signature) == 64

    def test_orphan_detection(self) -> None:
        report = LineageReconciler().reconcile(
            signing_key=KEY, nodes=[_node("b", ("missing",), 1001.0)]
        )
        assert report.orphan_nodes == ("b",)
        assert not report.is_consistent

    def test_clock_skew_inversion(self) -> None:
        report = LineageReconciler().reconcile(
            signing_key=KEY, nodes=[_node("a", (), 1005.0), _node("b", ("a",), 1000.0)]
        )
        assert report.clock_skew_inversions == (("b", "a"),)
        assert not report.is_consistent

    def test_digest_mismatch(self) -> None:
        node = LineageNode("a", (), "0" * 64, 1000.0, "s1")
        report = LineageReconciler().reconcile(signing_key=KEY, nodes=[node])
        assert report.digest_mismatches == ("a",)
        assert not report.is_consistent

    def test_thousand_nodes_under_100ms(self) -> None:
        nodes = [_node("n0", (), 1000.0)]
        for i in range(1, 1000):
            nodes.append(_node(f"n{i}", (f"n{i - 1}",), 1000.0 + i))
        start = time.perf_counter()
        report = LineageReconciler().reconcile(nodes, signing_key=KEY)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        assert report.is_consistent
        assert elapsed_ms < 100.0

    def test_validation(self) -> None:
        reconciler = LineageReconciler()
        # There is no default key: an unsigned report is refused outright.
        with pytest.raises(ValueError, match="signing_key is required"):
            reconciler.reconcile([_node("a")])
        with pytest.raises(ValueError, match="signing_key is required"):
            reconciler.reconcile([_node("a")], None)
        with pytest.raises(ValueError, match="at least 16 bytes"):
            reconciler.reconcile([_node("a")], b"")
        with pytest.raises(ValueError, match="at least 16 bytes"):
            reconciler.reconcile([_node("a")], b"short-key")
        with pytest.raises(ValueError, match="must be bytes"):
            reconciler.reconcile([_node("a")], "key")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            reconciler.reconcile(["x"], KEY)  # type: ignore[list-item]
        with pytest.raises(ValueError):
            reconciler.reconcile([_node("a"), _node("a")], KEY)
        with pytest.raises(ValueError, match="must be finite"):
            LineageNode("a", (), "0" * 64, float("nan"), "s1")
        with pytest.raises(ValueError, match="must be finite"):
            LineageNode("a", (), "0" * 64, float("inf"), "s1")

    def test_two_node_cycle_is_rejected_even_with_equal_timestamps(self) -> None:
        # A timestamp comparison cannot see this: both nodes share a timestamp,
        # so only a structural DAG check catches it.
        first = _node("a", ("b",), 1000.0)
        second = _node("b", ("a",), 1000.0)
        report = LineageReconciler().reconcile([first, second], KEY)
        assert report.cycle_nodes == ("a", "b")
        assert report.is_consistent is False
        assert report.clock_skew_inversions == ()

    def test_three_node_cycle_is_rejected(self) -> None:
        nodes = [
            _node("a", ("c",), 1000.0),
            _node("b", ("a",), 1001.0),
            _node("c", ("b",), 1002.0),
        ]
        report = LineageReconciler().reconcile(nodes, KEY)
        assert report.cycle_nodes == ("a", "b", "c")
        assert report.is_consistent is False

    def test_verify_report_round_trip_and_forgery(self) -> None:
        reconciler = LineageReconciler()
        report = reconciler.reconcile([_node("a", (), 1000.0)], KEY)
        assert reconciler.verify_report(report, KEY) is True
        assert reconciler.verify_report(report, b"another-signing-key-00002") is False
        tampered = LineageReconciliationReport(
            total_nodes=report.total_nodes,
            orphan_nodes=("injected",),
            clock_skew_inversions=report.clock_skew_inversions,
            digest_mismatches=report.digest_mismatches,
            is_consistent=False,
            signature=report.signature,
            cycle_nodes=report.cycle_nodes,
        )
        assert reconciler.verify_report(tampered, KEY) is False
        with pytest.raises(TypeError):
            reconciler.verify_report("report", KEY)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="at least 16 bytes"):
            reconciler.verify_report(report, b"short")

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
        first = LineageReconciler().reconcile(nodes, signing_key=KEY)
        second = LineageReconciler().reconcile(nodes, signing_key=KEY)
        assert first.signature == second.signature
