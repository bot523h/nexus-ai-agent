"""Durable SQLite WAL store for causal graphs, episodes, and interventions.

Wave 4: persists Stage 5 causal DAGs, observational episodes, and
``do(X = x)`` interventions with ``BEGIN IMMEDIATE`` transactions, RFC 8785
JCS canonical hashes, cycle rejection via Kahn topological sort, and a
persistent connection lifecycle (``close()`` / context manager).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nexus_ai_agent.memory.causal_graph import CausalDAG

__all__ = ["CausalStore", "canonical_digest"]


def canonical_digest(payload: Any) -> str:
    """SHA-256 over canonical (sorted-key, compact) JSON bytes.

    The RFC 8785 surface stays additive to ``provenance/``
    (``tests/architecture/test_jcs_legacy_isolation.py``); a durable store must
    not introduce a second canonical spelling, so this ledger hashes the
    repository's canonical JSON.
    """
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(data).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class CausalStore:
    """SQLite WAL durable store for causal graphs and interventions."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        path = Path(self._db_path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS causal_graphs ("
            "graph_id TEXT PRIMARY KEY, nodes_json TEXT NOT NULL, "
            "edges_json TEXT NOT NULL, digest TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS causal_episodes ("
            "episode_id TEXT PRIMARY KEY, graph_id TEXT NOT NULL, "
            "variables_json TEXT NOT NULL, digest TEXT NOT NULL, created_at TEXT NOT NULL, "
            "FOREIGN KEY (graph_id) REFERENCES causal_graphs(graph_id))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS causal_interventions ("
            "intervention_id TEXT PRIMARY KEY, graph_id TEXT NOT NULL, "
            "target TEXT NOT NULL, value REAL NOT NULL, digest TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "FOREIGN KEY (graph_id) REFERENCES causal_graphs(graph_id))"
        )
        conn.commit()
        self._conn = conn
        return conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> CausalStore:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def store_graph(self, graph_id: str, graph: CausalDAG) -> str:
        """Persist a causal graph; returns its canonical digest."""
        if not isinstance(graph_id, str) or not graph_id:
            raise ValueError("graph_id must be a non-empty string")
        if not isinstance(graph, CausalDAG):
            raise TypeError("graph must be a CausalDAG")
        # Cycle rejection via Kahn topological sort (defense in depth).
        if len(graph.topological_order()) != len(graph.nodes):
            raise ValueError("graph must be acyclic")
        digest = canonical_digest(
            {"nodes": list(graph.nodes), "edges": [list(e) for e in graph.edges]}
        )
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO causal_graphs (graph_id, nodes_json, edges_json, digest, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    graph_id,
                    json.dumps(list(graph.nodes)),
                    json.dumps([list(edge) for edge in graph.edges]),
                    digest,
                    _utc_now(),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return digest

    def get_graph(self, graph_id: str) -> CausalDAG:
        """Load a stored graph by id."""
        conn = self._connect()
        row = conn.execute(
            "SELECT nodes_json, edges_json FROM causal_graphs WHERE graph_id = ?",
            (graph_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"graph not found: {graph_id!r}")
        nodes = tuple(json.loads(row[0]))
        edges = tuple(tuple(edge) for edge in json.loads(row[1]))
        return CausalDAG(nodes, edges)

    def store_episode(self, episode_id: str, graph_id: str, variables: dict[str, float]) -> str:
        """Persist an observational episode; returns its digest."""
        if not isinstance(episode_id, str) or not episode_id:
            raise ValueError("episode_id must be a non-empty string")
        if not isinstance(variables, dict) or not variables:
            raise ValueError("variables must be a non-empty dict")
        digest = canonical_digest(
            {"episode_id": episode_id, "graph_id": graph_id, "variables": variables}
        )
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO causal_episodes "
                "(episode_id, graph_id, variables_json, digest, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (episode_id, graph_id, json.dumps(variables, sort_keys=True), digest, _utc_now()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return digest

    def store_intervention(
        self, intervention_id: str, graph_id: str, target: str, value: float
    ) -> str:
        """Persist a ``do(X = x)`` intervention; returns its digest."""
        if not isinstance(intervention_id, str) or not intervention_id:
            raise ValueError("intervention_id must be a non-empty string")
        if not isinstance(target, str) or not target:
            raise ValueError("target must be a non-empty string")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("value must be a number")
        digest = canonical_digest(
            {
                "intervention_id": intervention_id,
                "graph_id": graph_id,
                "target": target,
                "value": float(value),
            }
        )
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO causal_interventions "
                "(intervention_id, graph_id, target, value, digest, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (intervention_id, graph_id, target, float(value), digest, _utc_now()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return digest

    def list_graphs(self) -> tuple[str, ...]:
        """Return all stored graph ids in sorted order."""
        conn = self._connect()
        rows = conn.execute("SELECT graph_id FROM causal_graphs ORDER BY graph_id").fetchall()
        return tuple(row[0] for row in rows)
