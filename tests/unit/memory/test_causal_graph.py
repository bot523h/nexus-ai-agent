"""Adversarial and differential checks for canonical bounded graph analysis."""

from dataclasses import FrozenInstanceError
from itertools import combinations

import pytest

from nexus_ai_agent.memory.causal_graph import (
    BackdoorSearchResult,
    SearchStatus,
    is_d_separated,
    minimum_backdoor_adjustment_set,
)
from nexus_ai_agent.nagar.causal_memory import (
    CausalEffectError,
    CausalGraph,
    ConditionalProbabilityTable,
    StructuralCausalModel,
    is_valid_backdoor_set,
)
from nexus_ai_agent.nagar.causal_memory import (
    is_d_separated as legacy_separated,
)


def test_basic_paths_and_multiple_endpoints() -> None:
    graph = CausalGraph(tuple("ABCDEF"), (("A", "C"), ("B", "C"), ("C", "D"), ("E", "F")))
    assert is_d_separated(graph, {"A"}, {"B"})
    assert not is_d_separated(graph, {"A"}, {"B"}, {"C"})
    assert not is_d_separated(graph, {"A"}, {"B"}, {"D"})
    assert is_d_separated(graph, {"A", "B"}, {"E", "F"})
    assert not is_d_separated(graph, {"A", "E"}, {"D", "F"})
    assert is_d_separated(graph, {"A"}, {"D"}, {"C"})


def test_backdoor_search_and_descendant_exclusion() -> None:
    # A is a descendant of X and lies on the backdoor path X <- Z -> A -> Y.
    # If descendants were allowed, A would win the lexical tie over Z.
    graph = CausalGraph(("X", "Y", "Z", "A"), (("Z", "X"), ("Z", "A"), ("X", "A"), ("A", "Y")))
    result = minimum_backdoor_adjustment_set(graph, "X", "Y")
    assert result == BackdoorSearchResult(SearchStatus.SUCCESS, frozenset({"Z"}), 2, 1)
    assert not is_valid_backdoor_set(graph, "X", "Y", {"A"})
    assert is_valid_backdoor_set(graph, "X", "Y", set(result.adjustment or ()))
    direct = CausalGraph(("X", "Y"), (("X", "Y"),))
    assert minimum_backdoor_adjustment_set(direct, "X", "Y").adjustment == frozenset()


def test_exhaustion_and_exhaustive_impossibility() -> None:
    graph = CausalGraph(("X", "Y", "A", "B"), (("Y", "X"),))
    incomplete = minimum_backdoor_adjustment_set(graph, "X", "Y", max_evaluations=3)
    assert incomplete == BackdoorSearchResult(SearchStatus.SEARCH_BUDGET_EXHAUSTED, None, 3, 2)
    complete = minimum_backdoor_adjustment_set(graph, "X", "Y", max_evaluations=4)
    assert complete == BackdoorSearchResult(SearchStatus.NO_VALID_SET, None, 4, 2)
    assert minimum_backdoor_adjustment_set(graph, "X", "Y", max_evaluations=0).evaluations == 0
    with pytest.raises(ValueError):
        minimum_backdoor_adjustment_set(graph, "X", "Y", max_evaluations=10001)
    with pytest.raises(TypeError):
        minimum_backdoor_adjustment_set(graph, "X", "Y", max_evaluations=True)


def test_differential_all_four_node_ordered_dags() -> None:
    """Enumerate all 64 DAGs compatible with the fixed order A, B, C, D."""
    nodes = ("A", "B", "C", "D")
    possible = list(combinations(nodes, 2))
    for mask in range(1 << len(possible)):
        graph = CausalGraph(
            nodes, tuple(edge for i, edge in enumerate(possible) if mask & (1 << i))
        )
        for x in nodes:
            for y in nodes:
                if x == y:
                    continue
                others = set(nodes) - {x, y}
                for size in range(len(others) + 1):
                    for z in combinations(sorted(others), size):
                        assert is_d_separated(graph, {x}, {y}, z) == legacy_separated(
                            graph, x, y, set(z)
                        )
                result = minimum_backdoor_adjustment_set(graph, x, y)
                valid = [
                    frozenset(z)
                    for size in range(len(others) + 1)
                    for z in combinations(sorted(others), size)
                    if is_valid_backdoor_set(graph, x, y, set(z))
                ]
                assert result.adjustment == (valid[0] if valid else None)
                assert result.status == (
                    SearchStatus.SUCCESS if valid else SearchStatus.NO_VALID_SET
                )


def test_validation_immutability_and_model_integration() -> None:
    for nodes, edges in [
        (("X", "X"), ()),
        (("X",), (("X", "X"),)),
        (("X", "Y"), (("X", "Y"), ("Y", "X"))),
        (("X", "Y"), (("X", "Y"), ("X", "Y"))),
    ]:
        with pytest.raises(CausalEffectError):
            CausalGraph(nodes, edges)
    graph = CausalGraph(("X", "Y"), (("X", "Y"),))
    with pytest.raises(FrozenInstanceError):
        graph.edges = ()  # type: ignore[misc]
    with pytest.raises(CausalEffectError):
        is_d_separated(graph, {"X"}, {"unknown"})
    with pytest.raises(CausalEffectError):
        is_d_separated(graph, {"X"}, {"Y"}, {"X"})
    with pytest.raises(TypeError):
        is_d_separated(graph, "X", {"Y"})
    cpts = {
        "X": ConditionalProbabilityTable("X", (), {(): {"0": 1.0}}),
        "Y": ConditionalProbabilityTable("Y", ("X",), {("0",): {"0": 1.0}}),
    }
    model = StructuralCausalModel(graph, cpts, {"X": ("0",), "Y": ("0",)})
    assert not is_d_separated(model.graph, {"X"}, {"Y"})
    assert minimum_backdoor_adjustment_set(model.graph, "X", "Y").adjustment == frozenset()
    assert model.interventional_distribution("Y", {"X": "0"})["0"] == 1.0


def test_query_validation_and_hard_size_limit() -> None:
    graph = CausalGraph(("X", "Y"), ())
    with pytest.raises(TypeError):
        is_d_separated(None, {"X"}, {"Y"})  # type: ignore[arg-type]
    with pytest.raises(CausalEffectError):
        is_d_separated(graph, {1}, {"Y"})  # type: ignore[arg-type]
    with pytest.raises(CausalEffectError):
        is_d_separated(graph, set(), {"Y"})
    huge = CausalGraph(tuple(f"N{i}" for i in range(2001)), ())
    with pytest.raises(CausalEffectError, match="size limit"):
        is_d_separated(huge, {"N0"}, {"N1"})


def test_wide_collider_avoids_quadratic_moral_graph() -> None:
    parents = tuple(f"P{i}" for i in range(500))
    graph = CausalGraph((*parents, "C"), tuple((p, "C") for p in parents))
    assert is_d_separated(graph, {"P0"}, {"P1"})
    assert not is_d_separated(graph, {"P0"}, {"P1"}, {"C"})


def test_canonical_graph_export_identity() -> None:
    from nexus_ai_agent.memory.causal_graph import CausalGraph as analysis_graph
    from nexus_ai_agent.nagar.causal_memory import CausalGraph as canonical_graph

    assert analysis_graph is canonical_graph


def _path_oracle(graph: CausalGraph, x: str, y: str, observed: set[str]) -> bool:
    """Independent simple-path criterion; returns True when all paths are blocked."""
    edges = set(graph.edges)
    ancestors = set(observed)
    changed = True
    while changed:
        before = len(ancestors)
        ancestors.update(parent for parent, child in edges if child in ancestors)
        changed = len(ancestors) != before
    neighbors: dict[str, set[str]] = {node: set() for node in graph.nodes}
    for parent, child in edges:
        neighbors[parent].add(child)
        neighbors[child].add(parent)
    pending: list[tuple[str, ...]] = [(x,)]
    while pending:
        path = pending.pop()
        if path[-1] == y:
            active = True
            for a, b, c in zip(path, path[1:], path[2:], strict=False):
                collider = (a, b) in edges and (c, b) in edges
                if (collider and b not in ancestors) or (not collider and b in observed):
                    active = False
                    break
            if active:
                return False
        else:
            pending.extend((*path, node) for node in neighbors[path[-1]] if node not in path)
    return True


def test_independent_active_path_oracle() -> None:
    """Compare all 64 DAGs compatible with fixed topological order A, B, C, D."""
    nodes = ("A", "B", "C", "D")
    possible = list(combinations(nodes, 2))
    for mask in range(1 << len(possible)):
        graph = CausalGraph(
            nodes, tuple(edge for i, edge in enumerate(possible) if mask & (1 << i))
        )
        for x, y in combinations(nodes, 2):
            others = sorted(set(nodes) - {x, y})
            for size in range(len(others) + 1):
                for z in combinations(others, size):
                    assert is_d_separated(graph, {x}, {y}, z) == _path_oracle(graph, x, y, set(z))


@pytest.mark.parametrize("count", [1999, 2000, 2001])
def test_node_count_boundary_for_both_queries(count: int) -> None:
    graph = CausalGraph(tuple(f"N{i}" for i in range(count)), ())
    if count > 2000:
        with pytest.raises(CausalEffectError, match="size limit"):
            is_d_separated(graph, {"N0"}, {"N1"})
        with pytest.raises(CausalEffectError, match="size limit"):
            minimum_backdoor_adjustment_set(graph, "N0", "N1", max_evaluations=0)
    else:
        assert is_d_separated(graph, {"N0"}, {"N1"})
        assert minimum_backdoor_adjustment_set(graph, "N0", "N1", max_evaluations=0).status == (
            SearchStatus.SEARCH_BUDGET_EXHAUSTED
        )


@pytest.mark.parametrize("count", [9999, 10000, 10001])
def test_edge_count_boundary_for_both_queries(count: int) -> None:
    nodes = tuple(f"N{i:03}" for i in range(143))
    graph = CausalGraph(nodes, tuple(combinations(nodes, 2))[:count])
    assert len(graph.nodes) <= 2000 and len(graph.edges) == count
    if count > 10000:
        with pytest.raises(CausalEffectError, match="size limit"):
            is_d_separated(graph, {nodes[0]}, {nodes[1]})
        with pytest.raises(CausalEffectError, match="size limit"):
            minimum_backdoor_adjustment_set(graph, nodes[0], nodes[1], max_evaluations=0)
    else:
        assert not is_d_separated(graph, {nodes[0]}, {nodes[1]})
        assert minimum_backdoor_adjustment_set(
            graph, nodes[0], nodes[1], max_evaluations=0
        ).status == (SearchStatus.SEARCH_BUDGET_EXHAUSTED)


def test_evaluation_budget_boundaries_and_bool() -> None:
    graph = CausalGraph(("X", "Y"), ())
    for invalid in (-1, 10001):
        with pytest.raises(ValueError):
            minimum_backdoor_adjustment_set(graph, "X", "Y", max_evaluations=invalid)
    for invalid_bool in (False, True):
        with pytest.raises(TypeError):
            minimum_backdoor_adjustment_set(graph, "X", "Y", max_evaluations=invalid_bool)
    assert minimum_backdoor_adjustment_set(graph, "X", "Y", max_evaluations=0).status == (
        SearchStatus.SEARCH_BUDGET_EXHAUSTED
    )
    for budget in (1, 9999, 10000):
        assert minimum_backdoor_adjustment_set(graph, "X", "Y", max_evaluations=budget).status == (
            SearchStatus.SUCCESS
        )


def test_lexical_tie_breaking() -> None:
    graph = CausalGraph(("X", "Y", "A", "B"), (("B", "A"), ("A", "X"), ("B", "Y")))
    assert minimum_backdoor_adjustment_set(graph, "X", "Y").adjustment == frozenset({"A"})


def test_the_memory_package_is_the_public_analysis_surface() -> None:
    """The bounded search must be importable from the package, not only the module.

    ``nagar.causal_memory.do_calculus`` validates a candidate adjustment set; it
    never *finds* one. This analysis layer is the only search in the tree, so if
    the package stopped re-exporting it, no production caller could reach it.
    """
    import nexus_ai_agent.memory as memory

    assert memory.__all__ == [
        "BackdoorSearchResult",
        "SearchStatus",
        "is_d_separated",
        "minimum_backdoor_adjustment_set",
    ]
    for name in memory.__all__:
        assert getattr(memory, name) is not None, name
    graph = CausalGraph(("Z", "X", "Y"), (("Z", "X"), ("Z", "Y"), ("X", "Y")))
    result = memory.minimum_backdoor_adjustment_set(graph, "X", "Y")
    assert result.status is memory.SearchStatus.SUCCESS
    assert result.adjustment == frozenset({"Z"})
    assert is_valid_backdoor_set(graph, "X", "Y", {"Z"})
