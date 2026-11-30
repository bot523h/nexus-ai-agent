"""Stage 5 causal DAG with exact d-separation (Wave 4).

A validated directed acyclic graph over named variables.  Cycles are
rejected at construction via Kahn's topological sort.  D-separation is
decided by ancestral moralisation: restrict to the ancestors of
``{x, y} ∪ observed`` (the *closure* — not merely ``{x, y}``), moralise,
remove the observed nodes, and test connectivity.  The closure matters:
conditioning on a *descendant* of a collider opens the path through the
collider, so the ancestor set must include the ancestors of the observed
nodes themselves.  The multi-hop collider chain ``X -> M1 <- M2 -> Y``
conditioned on a descendant ``D`` of ``M1`` is the canonical regression
test for that distinction.
"""

from __future__ import annotations

import heapq
from collections.abc import Sequence
from dataclasses import dataclass

__all__ = ["CausalDAG"]


@dataclass(frozen=True)
class CausalDAG:
    """A validated causal DAG (nodes + directed edges, acyclic)."""

    nodes: tuple[str, ...]
    edges: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        nodes = tuple(self.nodes)
        if not nodes or len(set(nodes)) != len(nodes):
            raise ValueError("nodes must be non-empty and unique")
        if any(not isinstance(node, str) or not node for node in nodes):
            raise ValueError("node names must be non-empty strings")
        known = set(nodes)
        edges = tuple((parent, child) for parent, child in self.edges)
        for parent, child in edges:
            if parent not in known or child not in known:
                raise ValueError("edges must reference declared nodes")
            if parent == child:
                raise ValueError("self-loops are not allowed")
        if len(set(edges)) != len(edges):
            raise ValueError("duplicate edges are not allowed")
        object.__setattr__(self, "nodes", nodes)
        object.__setattr__(self, "edges", edges)
        if not self._is_acyclic():
            raise ValueError("graph must be acyclic")

    def _is_acyclic(self) -> bool:
        return len(self.topological_order()) == len(self.nodes)

    def _require(self, node: str) -> None:
        if node not in self.nodes:
            raise ValueError(f"unknown node {node!r}")

    def parents(self, node: str) -> tuple[str, ...]:
        self._require(node)
        return tuple(sorted(parent for parent, child in self.edges if child == node))

    def children(self, node: str) -> tuple[str, ...]:
        self._require(node)
        return tuple(sorted(child for parent, child in self.edges if parent == node))

    def ancestors(self, nodes: Sequence[str]) -> frozenset[str]:
        """All ancestors of ``nodes`` including ``nodes`` themselves."""
        for node in nodes:
            self._require(node)
        result: set[str] = set()
        frontier = list(nodes)
        while frontier:
            node = frontier.pop()
            if node in result:
                continue
            result.add(node)
            frontier.extend(self.parents(node))
        return frozenset(result)

    def descendants(self, node: str) -> frozenset[str]:
        self._require(node)
        result: set[str] = set()
        frontier = list(self.children(node))
        while frontier:
            current = frontier.pop()
            if current in result:
                continue
            result.add(current)
            frontier.extend(self.children(current))
        return frozenset(result)

    def topological_order(self) -> tuple[str, ...]:
        """Kahn topological order (deterministic: lexicographic ready set)."""
        indegree = {node: 0 for node in self.nodes}
        children: dict[str, list[str]] = {node: [] for node in self.nodes}
        for parent, child in self.edges:
            indegree[child] += 1
            children[parent].append(child)
        ready = [node for node in self.nodes if indegree[node] == 0]
        heapq.heapify(ready)
        order: list[str] = []
        while ready:
            node = heapq.heappop(ready)
            order.append(node)
            for child in sorted(children[node]):
                indegree[child] -= 1
                if indegree[child] == 0:
                    heapq.heappush(ready, child)
        return tuple(order)

    def without_outgoing(self, node: str) -> CausalDAG:
        """Graph surgery: remove all outgoing edges from ``node``."""
        self._require(node)
        return CausalDAG(self.nodes, tuple(edge for edge in self.edges if edge[0] != node))

    def ancestral_closure(self, nodes: Sequence[str]) -> frozenset[str]:
        """Ancestors of ``nodes`` including ``nodes`` — the Bayes-ball closure."""
        return self.ancestors(nodes)

    def is_d_separated(self, first: str, second: str, observed: set[str]) -> bool:
        """Exact d-separation by ancestral moralisation over the closure."""
        for node in {first, second} | set(observed):
            self._require(node)
        if first == second:
            return False
        # The closure MUST include ancestors of the observed nodes: conditioning
        # on a descendant of a collider opens the path through that collider.
        relevant = self.ancestors((first, second, *observed))
        adjacency: dict[str, set[str]] = {node: set() for node in relevant}
        for parent, child in self.edges:
            if parent in relevant and child in relevant:
                adjacency[parent].add(child)
                adjacency[child].add(parent)
        for node in relevant:
            parents = [parent for parent in self.parents(node) if parent in relevant]
            for left in parents:
                for right in parents:
                    if left != right:
                        adjacency[left].add(right)
        for node in observed:
            adjacency.pop(node, None)
            for neighbours in adjacency.values():
                neighbours.discard(node)
        if first not in adjacency or second not in adjacency:
            return True
        frontier = [first]
        seen = {first}
        while frontier:
            node = frontier.pop()
            if node == second:
                return False
            for neighbour in adjacency[node]:
                if neighbour not in seen:
                    seen.add(neighbour)
                    frontier.append(neighbour)
        return True

    def is_valid_backdoor_set(self, treatment: str, outcome: str, adjustment: set[str]) -> bool:
        """Pearl's back-door criterion on the mutilated graph."""
        for node in {treatment, outcome} | set(adjustment):
            self._require(node)
        if treatment == outcome:
            raise ValueError("treatment and outcome must differ")
        if treatment in adjustment or outcome in adjustment:
            return False
        descendants = self.descendants(treatment)
        if any(node in descendants for node in adjustment):
            return False
        mutilated = self.without_outgoing(treatment)
        return mutilated.is_d_separated(treatment, outcome, set(adjustment))
