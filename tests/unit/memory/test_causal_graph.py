import pytest

from nexus_ai_agent.memory.causal_graph import CausalGraph


def test_chain_and_fork_are_blocked_by_conditioning() -> None:
    graph = CausalGraph("ABC", [("A", "B"), ("B", "C")])
    assert graph.topological_sort() == ("A", "B", "C")
    assert not graph.is_d_separated({"A"}, {"C"})
    assert graph.is_d_separated({"A"}, {"C"}, {"B"})
    fork = CausalGraph("ABC", [("B", "A"), ("B", "C")])
    assert fork.is_d_separated({"A"}, {"C"}, {"B"})
    assert fork.minimal_backdoor_adjustment_set("A", "C") == frozenset({"B"})


def test_collider_and_descendant_conditioning() -> None:
    graph = CausalGraph("ABCD", [("A", "C"), ("B", "C"), ("C", "D")])
    assert graph.is_d_separated({"A"}, {"B"})
    assert not graph.is_d_separated({"A"}, {"B"}, {"C"})
    assert not graph.is_d_separated({"A"}, {"B"}, {"D"})
    moral = graph.ancestral_moral_graph({"D"})
    assert "B" in moral["A"]
    with pytest.raises(TypeError):
        moral["A"] = frozenset()  # type: ignore[index]


def test_backdoor_excludes_descendants_and_can_be_impossible() -> None:
    graph = CausalGraph("XYM", [("X", "M"), ("M", "Y")])
    assert graph.minimal_backdoor_adjustment_set("X", "Y") == frozenset()
    # An unblocked edge from outcome to exposure cannot be adjusted away.
    reverse = CausalGraph("XY", [("Y", "X")])
    assert reverse.minimal_backdoor_adjustment_set("X", "Y") is None


def test_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        CausalGraph("AB", [("A", "B"), ("B", "A")])
    with pytest.raises(ValueError):
        CausalGraph("A", [("A", "B")])
    graph = CausalGraph("AB", [])
    for x, y, z in [
        ({"A"}, {"A"}, set()),
        (set(), {"B"}, set()),
        ({"A"}, {"B"}, {"A"}),
        ({"C"}, {"B"}, set()),
    ]:
        with pytest.raises(ValueError):
            graph.is_d_separated(x, y, z)
    with pytest.raises(ValueError):
        graph.minimal_backdoor_adjustment_set("A", "A")
