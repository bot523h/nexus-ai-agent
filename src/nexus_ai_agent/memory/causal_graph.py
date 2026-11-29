"""Finite causal DAGs, d-separation and Pearl's backdoor criterion.

This module provides graph-theoretic identification only.  A valid adjustment
set does not establish that the supplied graph correctly models the world.
"""

from collections import deque
from collections.abc import Iterable, Mapping
from itertools import combinations
from types import MappingProxyType


class CausalGraph:
    """An immutable directed acyclic graph with string node identifiers."""

    def __init__(self, nodes: Iterable[str], edges: Iterable[tuple[str, str]]) -> None:
        node_set = frozenset(nodes)
        if any(not isinstance(node, str) or not node for node in node_set):
            raise ValueError("nodes must be nonempty strings")
        parents: dict[str, set[str]] = {node: set() for node in node_set}
        children: dict[str, set[str]] = {node: set() for node in node_set}
        for parent, child in edges:
            if parent not in node_set or child not in node_set:
                raise ValueError("edge endpoint is not a graph node")
            parents[child].add(parent)
            children[parent].add(child)
        self._parents: Mapping[str, frozenset[str]] = MappingProxyType(
            {node: frozenset(value) for node, value in parents.items()}
        )
        self._children: Mapping[str, frozenset[str]] = MappingProxyType(
            {node: frozenset(value) for node, value in children.items()}
        )
        self.topological_sort()  # Reject cycles immediately.

    @property
    def nodes(self) -> frozenset[str]:
        return frozenset(self._parents)

    def topological_sort(self) -> tuple[str, ...]:
        """Return a deterministic topological ordering, rejecting cycles."""
        import heapq

        degree = {node: len(parents) for node, parents in self._parents.items()}
        ready = [node for node, count in degree.items() if count == 0]
        heapq.heapify(ready)
        result: list[str] = []
        while ready:
            node = heapq.heappop(ready)
            result.append(node)
            for child in self._children[node]:
                degree[child] -= 1
                if degree[child] == 0:
                    heapq.heappush(ready, child)
        if len(result) != len(degree):
            raise ValueError("causal graph contains a directed cycle")
        return tuple(result)

    def _validate(self, *sets: frozenset[str]) -> None:
        if any(not group <= self.nodes for group in sets):
            raise ValueError("unknown graph node")

    @staticmethod
    def _closure(start: frozenset[str], links: Mapping[str, frozenset[str]]) -> frozenset[str]:
        seen = set(start)
        pending = list(start)
        while pending:
            for neighbor in links[pending.pop()]:
                if neighbor not in seen:
                    seen.add(neighbor)
                    pending.append(neighbor)
        return frozenset(seen)

    def ancestral_moral_graph(self, nodes: Iterable[str]) -> Mapping[str, frozenset[str]]:
        """Return the undirected moral graph of the ancestors of ``nodes``."""
        selected = frozenset(nodes)
        self._validate(selected)
        ancestors = self._closure(selected, self._parents)
        adjacency: dict[str, set[str]] = {node: set() for node in ancestors}
        for child in ancestors:
            parents = self._parents[child] & ancestors
            for parent in parents:
                adjacency[parent].add(child)
                adjacency[child].add(parent)
            for left, right in combinations(sorted(parents), 2):
                adjacency[left].add(right)
                adjacency[right].add(left)
        return MappingProxyType({node: frozenset(value) for node, value in adjacency.items()})

    def is_d_separated(self, x: Iterable[str], y: Iterable[str], z: Iterable[str] = ()) -> bool:
        """Test d-separation using ancestral moralization and node deletion."""
        xs, ys, zs = frozenset(x), frozenset(y), frozenset(z)
        self._validate(xs, ys, zs)
        if not xs or not ys or xs & ys or xs & zs or ys & zs:
            raise ValueError("X and Y must be nonempty and X, Y, Z disjoint")
        graph = self.ancestral_moral_graph(xs | ys | zs)
        visited = set(xs)
        queue = deque(xs)
        while queue:
            node = queue.popleft()
            if node in ys:
                return False
            for neighbor in graph[node] - zs - visited:
                visited.add(neighbor)
                queue.append(neighbor)
        return True

    def minimal_backdoor_adjustment_set(self, exposure: str, outcome: str) -> frozenset[str] | None:
        """Find a minimum-cardinality backdoor set, or None if none exists.

        Exhaustive search is exponential in the number of eligible nodes; this
        is intended for small, explicitly modeled causal graphs. Ties are
        resolved lexicographically. Descendants of exposure are never eligible.
        """
        self._validate(frozenset((exposure, outcome)))
        if exposure == outcome:
            raise ValueError("exposure and outcome must differ")
        descendants = self._closure(frozenset((exposure,)), self._children)
        eligible = sorted(self.nodes - descendants - {outcome})
        edges = (
            (parent, child)
            for parent in self.nodes
            if parent != exposure
            for child in self._children[parent]
        )
        backdoor_graph = CausalGraph(self.nodes, edges)
        for size in range(len(eligible) + 1):
            for candidate in combinations(eligible, size):
                if backdoor_graph.is_d_separated({exposure}, {outcome}, candidate):
                    return frozenset(candidate)
        return None
