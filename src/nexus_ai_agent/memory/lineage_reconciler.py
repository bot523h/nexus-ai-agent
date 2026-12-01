"""Multi-session lineage reconciliation (Wave 4).

Reconciles memory/provenance DAGs across sessions: detects orphan nodes
(parents missing from the set), clock-skew inversions (a child timestamped
before its parent), and digest mismatches (recomputed canonical digest
differs from the recorded one).  The reconciler is O(N + E) and completes
well under 100 ms for 1,000-node graphs.  The report is cryptographically
signed with HMAC-SHA256 over its canonical bytes.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = ["LineageNode", "LineageReconciliationReport", "LineageReconciler", "compute_node_digest"]

#: The shortest signing key this reconciler will accept.  A hardcoded default
#: (the old ``b"nexus-lineage"``) is not a secret: it made every report
#: forgeable by anyone who read the source.
MIN_SIGNING_KEY_BYTES = 16


def compute_node_digest(
    node_id: str, parents: tuple[str, ...], timestamp: float, session_id: str
) -> str:
    """Canonical SHA-256 digest of a lineage node."""
    payload = json.dumps(
        {
            "node_id": node_id,
            "parents": list(parents),
            "timestamp": float(timestamp),
            "session_id": session_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class LineageNode:
    """One provenance node in a multi-session DAG."""

    node_id: str
    parents: tuple[str, ...]
    digest: str
    timestamp: float
    session_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, str) or not self.node_id:
            raise ValueError("node_id must be a non-empty string")
        if not isinstance(self.parents, tuple):
            raise TypeError("parents must be a tuple")
        if not isinstance(self.digest, str) or len(self.digest) != 64:
            raise ValueError("digest must be 64 hex characters")
        try:
            int(self.digest, 16)
        except ValueError as exc:
            raise ValueError("digest must be 64 hex characters") from exc
        if isinstance(self.timestamp, bool) or not isinstance(self.timestamp, (int, float)):
            raise TypeError("timestamp must be a number")
        if not math.isfinite(float(self.timestamp)):
            raise ValueError("timestamp must be finite")
        if not isinstance(self.session_id, str) or not self.session_id:
            raise ValueError("session_id must be a non-empty string")


@dataclass(frozen=True)
class LineageReconciliationReport:
    """Signed reconciliation verdict over a lineage DAG."""

    total_nodes: int
    orphan_nodes: tuple[str, ...]
    clock_skew_inversions: tuple[tuple[str, str], ...]
    digest_mismatches: tuple[str, ...]
    is_consistent: bool
    signature: str
    cycle_nodes: tuple[str, ...] = ()


def _validated_key(signing_key: Any) -> bytes:
    """Reject a missing, empty or short key: a weak HMAC is not a signature."""
    if not isinstance(signing_key, (bytes, bytearray)):
        raise ValueError("signing_key must be bytes")
    material = bytes(signing_key)
    if len(material) < MIN_SIGNING_KEY_BYTES:
        raise ValueError(
            f"signing_key must carry at least {MIN_SIGNING_KEY_BYTES} bytes; got {len(material)}"
        )
    return material


def _report_payload(report: LineageReconciliationReport) -> dict[str, Any]:
    """Exactly the fields the signature covers."""
    return {
        "clock_skew_inversions": [list(pair) for pair in report.clock_skew_inversions],
        "cycle_nodes": list(report.cycle_nodes),
        "digest_mismatches": list(report.digest_mismatches),
        "is_consistent": report.is_consistent,
        "orphan_nodes": list(report.orphan_nodes),
        "total_nodes": report.total_nodes,
    }


def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _signed_report(report: LineageReconciliationReport, key: bytes) -> str:
    return hmac.new(key, _canonical(_report_payload(report)), hashlib.sha256).hexdigest()


class LineageReconciler:
    """O(N + E) lineage reconciler with HMAC-signed reports."""

    def reconcile(
        self, nodes: Sequence[LineageNode], signing_key: bytes | None = None
    ) -> LineageReconciliationReport:
        """Reconcile ``nodes`` and return a signed report.

        ``signing_key`` is required: there is no default secret, because a
        default secret is a published secret.
        """
        if signing_key is None:
            raise ValueError("signing_key is required")
        key = _validated_key(signing_key)
        node_list = list(nodes)
        by_id: dict[str, LineageNode] = {}
        for node in node_list:
            if not isinstance(node, LineageNode):
                raise TypeError("nodes must be LineageNode instances")
            if node.node_id in by_id:
                raise ValueError(f"duplicate node_id: {node.node_id!r}")
            by_id[node.node_id] = node
        orphans: list[str] = []
        inversions: list[tuple[str, str]] = []
        mismatches: list[str] = []
        for node in node_list:
            expected = compute_node_digest(
                node.node_id, node.parents, float(node.timestamp), node.session_id
            )
            if expected != node.digest:
                mismatches.append(node.node_id)
            for parent_id in node.parents:
                parent = by_id.get(parent_id)
                if parent is None:
                    orphans.append(node.node_id)
                    break
                if float(node.timestamp) < float(parent.timestamp):
                    inversions.append((node.node_id, parent_id))
        cycles_t = self._cycle_members(node_list, by_id)
        orphans_t = tuple(sorted(set(orphans)))
        inversions_t = tuple(sorted(inversions))
        mismatches_t = tuple(sorted(mismatches))
        is_consistent = not orphans_t and not inversions_t and not mismatches_t and not cycles_t
        unsigned = LineageReconciliationReport(
            total_nodes=len(node_list),
            orphan_nodes=orphans_t,
            clock_skew_inversions=inversions_t,
            digest_mismatches=mismatches_t,
            is_consistent=is_consistent,
            signature="",
            cycle_nodes=cycles_t,
        )
        return LineageReconciliationReport(
            total_nodes=unsigned.total_nodes,
            orphan_nodes=unsigned.orphan_nodes,
            clock_skew_inversions=unsigned.clock_skew_inversions,
            digest_mismatches=unsigned.digest_mismatches,
            is_consistent=unsigned.is_consistent,
            signature=_signed_report(unsigned, key),
            cycle_nodes=unsigned.cycle_nodes,
        )

    @staticmethod
    def _cycle_members(
        node_list: Sequence[LineageNode], by_id: dict[str, LineageNode]
    ) -> tuple[str, ...]:
        """Every node that participates in a parent cycle (iterative 3-colour DFS).

        A timestamp comparison can never see a cycle whose members share a
        timestamp, so the DAG property has to be checked structurally.
        """
        white, grey, black = 0, 1, 2
        colour = {node.node_id: white for node in node_list}
        members: set[str] = set()
        for root in node_list:
            if colour[root.node_id] != white:
                continue
            colour[root.node_id] = grey
            stack: list[tuple[str, Iterator[str]]] = [
                (
                    root.node_id,
                    iter([parent for parent in root.parents if parent in by_id]),
                )
            ]
            on_stack: list[str] = [root.node_id]
            while stack:
                current, parents = stack[-1]
                parent = next(parents, None)
                if parent is None:
                    colour[current] = black
                    stack.pop()
                    on_stack.pop()
                    continue
                if colour[parent] == grey:
                    members.update(on_stack[on_stack.index(parent) :])
                elif colour[parent] == white:
                    colour[parent] = grey
                    node = by_id[parent]
                    stack.append(
                        (
                            parent,
                            iter([grand for grand in node.parents if grand in by_id]),
                        )
                    )
                    on_stack.append(parent)
        return tuple(sorted(members))

    def verify_report(self, report: LineageReconciliationReport, signing_key: bytes) -> bool:
        """True iff ``report.signature`` is the HMAC of this report under ``key``."""
        if not isinstance(report, LineageReconciliationReport):
            raise TypeError("report must be a LineageReconciliationReport")
        key = _validated_key(signing_key)
        expected = _signed_report(report, key)
        return hmac.compare_digest(expected, report.signature)
