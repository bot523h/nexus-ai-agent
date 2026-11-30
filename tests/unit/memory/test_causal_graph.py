"""Unit tests for the Stage 5 causal DAG (Wave 4).

The multi-hop collider chain ``X -> M1 <- M2 -> Y`` with a descendant
``D`` of ``M1`` is the canonical regression test: conditioning on ``D``
must open the path (not d-separated), while no conditioning keeps it
blocked (d-separated).  A Bayes-ball implementation that confuses the
observed set with the ancestral closure fails the descendant case.
"""

from __future__ import annotations

import pytest

from nexus_ai_agent.memory.causal_graph import CausalDAG


def _collider_graph() -> CausalDAG:
    return CausalDAG(
        ("X", "M1", "M2", "Y", "D"),
        (("X", "M1"), ("M2", "M1"), ("M2", "Y"), ("M1", "D")),
    )


class TestCausalDAG:
    def test_topological_order(self) -> None:
        graph = _collider_graph()
        order = graph.topological_order()
        assert order.index("X") < order.index("M1")
        assert order.index("M2") < order.index("M1")
        assert order.index("M2") < order.index("Y")
        assert order.index("M1") < order.index("D")

    def test_topological_order_is_lexicographically_minimal(self) -> None:
        # Two independent roots whose children are pushed at different times:
        # a heap keeps the ready set ordered (Y before Z), while an append-only
        # queue would emit Z first, so the exact order is the discriminator.
        graph = CausalDAG(("A", "B", "Y", "Z"), (("A", "Z"), ("B", "Y")))
        assert graph.topological_order() == ("A", "B", "Y", "Z")

    def test_parents_children_ancestors_descendants(self) -> None:
        graph = _collider_graph()
        assert graph.parents("M1") == ("M2", "X")
        assert graph.children("M2") == ("M1", "Y")
        assert graph.ancestors(("D",)) == frozenset({"D", "M1", "M2", "X"})
        assert graph.descendants("M2") == frozenset({"M1", "Y", "D"})

    def test_validation(self) -> None:
        with pytest.raises(ValueError):
            CausalDAG((), ())
        with pytest.raises(ValueError):
            CausalDAG(("A", "A"), ())
        with pytest.raises(ValueError):
            CausalDAG(("A", ""), ())
        with pytest.raises(ValueError):
            CausalDAG(("A", "B"), (("A", "C"),))
        with pytest.raises(ValueError):
            CausalDAG(("A", "B"), (("A", "A"),))
        with pytest.raises(ValueError):
            CausalDAG(("A", "B"), (("A", "B"), ("A", "B")))
        with pytest.raises(ValueError):
            CausalDAG(("A", "B"), (("A", "B"), ("B", "A")))

    def test_unknown_node(self) -> None:
        graph = _collider_graph()
        with pytest.raises(ValueError):
            graph.parents("Z")
        with pytest.raises(ValueError):
            graph.children("Z")
        with pytest.raises(ValueError):
            graph.descendants("Z")
        with pytest.raises(ValueError):
            graph.ancestors(("Z",))
        with pytest.raises(ValueError):
            graph.without_outgoing("Z")

    def test_without_outgoing(self) -> None:
        graph = _collider_graph()
        mutilated = graph.without_outgoing("M2")
        assert ("M2", "Y") not in mutilated.edges
        assert ("M2", "M1") not in mutilated.edges

    def test_ancestral_closure(self) -> None:
        graph = _collider_graph()
        assert graph.ancestral_closure(("D",)) == frozenset({"D", "M1", "M2", "X"})

    def test_collider_blocked_without_conditioning(self) -> None:
        graph = _collider_graph()
        assert graph.is_d_separated("X", "Y", set())

    def test_collider_descendant_opens_path(self) -> None:
        """Conditioning on a descendant of the collider opens the path."""
        graph = _collider_graph()
        assert not graph.is_d_separated("X", "Y", {"D"})

    def test_collider_conditioning_opens_path(self) -> None:
        graph = _collider_graph()
        assert not graph.is_d_separated("X", "Y", {"M1"})

    def test_chain_and_fork(self) -> None:
        chain = CausalDAG(("A", "B", "C"), (("A", "B"), ("B", "C")))
        assert chain.is_d_separated("A", "C", {"B"})
        assert not chain.is_d_separated("A", "C", set())
        fork = CausalDAG(("A", "B", "C"), (("B", "A"), ("B", "C")))
        assert fork.is_d_separated("A", "C", {"B"})
        assert not fork.is_d_separated("A", "C", set())

    def test_d_separation_validation(self) -> None:
        graph = _collider_graph()
        with pytest.raises(ValueError):
            graph.is_d_separated("X", "Z", set())
        assert not graph.is_d_separated("X", "X", set())

    def test_backdoor_criterion(self) -> None:
        graph = CausalDAG(("X", "Y", "Z"), (("Z", "X"), ("Z", "Y"), ("X", "Y")))
        assert graph.is_valid_backdoor_set("X", "Y", {"Z"})
        assert not graph.is_valid_backdoor_set("X", "Y", set())
        assert not graph.is_valid_backdoor_set("X", "Y", {"X"})
        assert not graph.is_valid_backdoor_set("X", "Y", {"Y"})
        with pytest.raises(ValueError):
            graph.is_valid_backdoor_set("X", "X", set())
        with pytest.raises(ValueError):
            graph.is_valid_backdoor_set("X", "Z", {"Q"})
        descendant_graph = CausalDAG(("X", "Y", "D"), (("X", "Y"), ("X", "D")))
        assert not descendant_graph.is_valid_backdoor_set("X", "Y", {"D"})
