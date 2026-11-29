"""Bounded causal analysis over the canonical NAGAR graph.

No graph state is retained: every query consumes the immutable graph of a
StructuralCausalModel directly. Bayes-ball uses linear-space adjacency rather
than moralizing a potentially quadratic clique. Search is cardinality-first,
lexicographic, and reports exhaustion separately from a proof of impossibility.
The bounds apply to this API, not to legacy NAGAR graph construction or queries.
"""

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from itertools import combinations

from nexus_ai_agent.nagar.causal_memory.do_calculus import (
    CausalEffectError,
)
from nexus_ai_agent.nagar.causal_memory.do_calculus import (
    CausalGraph as CausalGraph,
)

MAX_NODES = 2_000
MAX_EDGES = 10_000
MAX_EVALUATIONS = 10_000


class SearchStatus(str, Enum):
    SUCCESS = "SUCCESS"
    NO_VALID_SET = "NO_VALID_SET"
    SEARCH_BUDGET_EXHAUSTED = "SEARCH_BUDGET_EXHAUSTED"


@dataclass(frozen=True, slots=True)
class BackdoorSearchResult:
    status: SearchStatus
    adjustment: frozenset[str] | None
    evaluations: int
    eligible_candidates: int


def _query_sets(
    graph: CausalGraph, x: Iterable[str], y: Iterable[str], z: Iterable[str]
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    if not isinstance(graph, CausalGraph):
        raise TypeError("graph must be the canonical CausalGraph")
    if len(graph.nodes) > MAX_NODES or len(graph.edges) > MAX_EDGES:
        raise CausalEffectError("graph exceeds analysis size limit")
    if isinstance(x, str) or isinstance(y, str) or isinstance(z, str):
        raise TypeError("query sets must be collections of node names, not strings")
    xs, ys, zs = frozenset(x), frozenset(y), frozenset(z)
    if any(not isinstance(n, str) for n in xs | ys | zs):
        raise CausalEffectError("query node names must be strings")
    if not xs or not ys or xs & ys or xs & zs or ys & zs:
        raise CausalEffectError("X and Y must be nonempty and X, Y, Z disjoint")
    if not (xs | ys | zs) <= set(graph.nodes):
        raise CausalEffectError("unknown query node")
    return xs, ys, zs


def _adjacency(
    graph: CausalGraph, excluded_outgoing: frozenset[str] = frozenset()
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    parents: dict[str, list[str]] = {node: [] for node in graph.nodes}
    children: dict[str, list[str]] = {node: [] for node in graph.nodes}
    for parent, child in graph.edges:
        if parent not in excluded_outgoing:
            parents[child].append(parent)
            children[parent].append(child)
    return parents, children


def _reachable(start: Iterable[str], links: dict[str, list[str]]) -> set[str]:
    seen = set(start)
    pending = list(seen)
    while pending:
        for neighbor in links[pending.pop()]:
            if neighbor not in seen:
                seen.add(neighbor)
                pending.append(neighbor)
    return seen


def _separated(
    parents: dict[str, list[str]],
    children: dict[str, list[str]],
    xs: frozenset[str],
    ys: frozenset[str],
    zs: frozenset[str],
) -> bool:
    # Up means arrival from a child; down means arrival from a parent.
    ancestors_of_observed = _reachable(zs, parents)
    queue = deque((node, True) for node in xs)
    visited: set[tuple[str, bool]] = set()
    while queue:
        node, up = queue.popleft()
        if (node, up) in visited:
            continue
        visited.add((node, up))
        if node in ys:
            return False
        if up and node not in zs:
            queue.extend((parent, True) for parent in parents[node])
            queue.extend((child, False) for child in children[node])
        elif not up:
            if node not in zs:
                queue.extend((child, False) for child in children[node])
            if node in ancestors_of_observed:
                queue.extend((parent, True) for parent in parents[node])
    return True


def is_d_separated(
    graph: CausalGraph, x: Iterable[str], y: Iterable[str], z: Iterable[str] = ()
) -> bool:
    """Determine d-separation of disjoint, nonempty endpoint sets in O(V+E)."""
    xs, ys, zs = _query_sets(graph, x, y, z)
    parents, children = _adjacency(graph)
    return _separated(parents, children, xs, ys, zs)


def minimum_backdoor_adjustment_set(
    graph: CausalGraph,
    exposure: str,
    outcome: str,
    *,
    max_evaluations: int = 1_000,
) -> BackdoorSearchResult:
    """Find a smallest Pearl backdoor set within an explicit evaluation budget.

    NO_VALID_SET is returned only after every one of the 2**n eligible
    subsets has been evaluated. SEARCH_BUDGET_EXHAUSTED is inconclusive.
    max_evaluations is capped by MAX_EVALUATIONS and may be zero.
    """
    if isinstance(max_evaluations, bool) or not isinstance(max_evaluations, int):
        raise TypeError("max_evaluations must be an integer")
    if not 0 <= max_evaluations <= MAX_EVALUATIONS:
        raise ValueError("max_evaluations outside supported bounds")
    xs, ys, _ = _query_sets(graph, (exposure,), (outcome,), ())
    _, children = _adjacency(graph)
    descendants = _reachable(xs, children)
    eligible = sorted(set(graph.nodes) - descendants - ys)
    parents, mutilated_children = _adjacency(graph, xs)
    evaluations = 0
    for size in range(len(eligible) + 1):
        for candidate in combinations(eligible, size):
            if evaluations == max_evaluations:
                return BackdoorSearchResult(
                    SearchStatus.SEARCH_BUDGET_EXHAUSTED, None, evaluations, len(eligible)
                )
            evaluations += 1
            adjustment = frozenset(candidate)
            if _separated(parents, mutilated_children, xs, ys, adjustment):
                return BackdoorSearchResult(
                    SearchStatus.SUCCESS, adjustment, evaluations, len(eligible)
                )
    return BackdoorSearchResult(SearchStatus.NO_VALID_SET, None, evaluations, len(eligible))
