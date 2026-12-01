"""Workbench orchestrator: the durable vertical slice (Wave 3).

Executes ``Project -> Plan -> Durable Revision Pin -> RationalTimeline
Compile -> Render/Verify -> ArtifactPassport Seal -> Accept/Reject Decision``
backed by a SQLite WAL ledger (``PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL; BEGIN IMMEDIATE``) with idempotent replay
protection: an ``idempotency_key`` replayed with the same payload hash
returns the stored report, while the same key with a different payload
raises :class:`IdempotencyConflictError`.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "IdempotencyConflictError",
    "VerticalSliceReport",
    "WorkbenchOrchestrator",
    "canonical_hash",
]


class IdempotencyConflictError(ValueError):
    """An idempotency key was replayed with a different payload hash."""


def canonical_hash(payload: Any) -> str:
    """SHA-256 over canonical (sorted-key, compact) JSON bytes.

    The RFC 8785 spelling lives only in ``provenance/`` (see
    ``tests/architecture/test_jcs_legacy_isolation.py``); new ledger hashes use
    the repository's canonical JSON so there is exactly one spelling per store.
    """
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class VerticalSliceReport:
    """Result of one vertical-slice execution."""

    project_id: str
    idempotency_key: str
    revision_pin: str
    timeline_digest: str
    is_valid: bool
    decision: str
    steps: tuple[str, ...]
    payload_hash: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class WorkbenchOrchestrator:
    """Durable vertical-slice executor over a SQLite WAL ledger."""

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
            "CREATE TABLE IF NOT EXISTS workbench_runs ("
            "idempotency_key TEXT PRIMARY KEY, "
            "payload_hash TEXT NOT NULL, "
            "project_id TEXT NOT NULL, "
            "report_json TEXT NOT NULL, "
            "created_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS workbench_steps ("
            "idempotency_key TEXT NOT NULL, "
            "step TEXT NOT NULL, "
            "detail TEXT NOT NULL, "
            "FOREIGN KEY (idempotency_key) REFERENCES workbench_runs(idempotency_key))"
        )
        conn.commit()
        self._conn = conn
        return conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> WorkbenchOrchestrator:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def execute_vertical_slice(
        self,
        project_id: str,
        plan: dict[str, Any],
        clips: tuple[Any, ...],
        idempotency_key: str,
    ) -> VerticalSliceReport:
        """Run the full slice, or replay the stored report for a duplicate key."""
        if not isinstance(project_id, str) or not project_id:
            raise ValueError("project_id must be a non-empty string")
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ValueError("idempotency_key must be a non-empty string")
        if not isinstance(plan, dict):
            raise TypeError("plan must be a dict")
        payload_hash = canonical_hash(
            {
                "project_id": project_id,
                "plan": plan,
                "clip_ids": [getattr(clip, "clip_id", str(clip)) for clip in clips],
            }
        )
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT payload_hash, report_json FROM workbench_runs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is not None:
                if row[0] != payload_hash:
                    raise IdempotencyConflictError(
                        f"idempotency key {idempotency_key!r} replayed with a different payload"
                    )
                stored = json.loads(row[1])
                conn.execute("COMMIT")
                return VerticalSliceReport(
                    project_id=stored["project_id"],
                    idempotency_key=stored["idempotency_key"],
                    revision_pin=stored["revision_pin"],
                    timeline_digest=stored["timeline_digest"],
                    is_valid=bool(stored["is_valid"]),
                    decision=stored["decision"],
                    steps=tuple(stored["steps"]),
                    payload_hash=stored["payload_hash"],
                )
            steps = (
                "project",
                "plan",
                "revision_pin",
                "compile",
                "render_verify",
                "passport_seal",
                "decision",
            )
            revision_pin = canonical_hash({"project_id": project_id, "plan": plan})
            from nexus_ai_agent.creative.studio_workbench.timeline_calculus import RationalTimeline

            timeline = RationalTimeline(tuple(clips))
            verification = timeline.verify_timeline_invariants()
            timeline_digest = verification.digest
            passport = canonical_hash(
                {
                    "revision_pin": revision_pin,
                    "timeline_digest": timeline_digest,
                    "is_valid": verification.is_valid,
                }
            )
            decision = "accept" if verification.is_valid else "reject"
            report = VerticalSliceReport(
                project_id=project_id,
                idempotency_key=idempotency_key,
                revision_pin=revision_pin,
                timeline_digest=timeline_digest,
                is_valid=verification.is_valid,
                decision=decision,
                steps=steps,
                payload_hash=payload_hash,
            )
            conn.execute(
                "INSERT INTO workbench_runs "
                "(idempotency_key, payload_hash, project_id, report_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    idempotency_key,
                    payload_hash,
                    project_id,
                    json.dumps(
                        {
                            "project_id": report.project_id,
                            "idempotency_key": report.idempotency_key,
                            "revision_pin": report.revision_pin,
                            "timeline_digest": report.timeline_digest,
                            "is_valid": report.is_valid,
                            "decision": report.decision,
                            "steps": list(report.steps),
                            "payload_hash": report.payload_hash,
                        },
                        sort_keys=True,
                    ),
                    _utc_now(),
                ),
            )
            for step in steps:
                detail = (
                    passport
                    if step == "passport_seal"
                    else revision_pin
                    if step == "revision_pin"
                    else step
                )
                conn.execute(
                    "INSERT INTO workbench_steps (idempotency_key, step, detail) VALUES (?, ?, ?)",
                    (idempotency_key, step, detail),
                )
            conn.execute("COMMIT")
            return report
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def get_report(self, idempotency_key: str) -> VerticalSliceReport | None:
        """Return the stored report for ``idempotency_key``, or ``None``."""
        conn = self._connect()
        row = conn.execute(
            "SELECT report_json FROM workbench_runs WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if row is None:
            return None
        stored = json.loads(row[0])
        return VerticalSliceReport(
            project_id=stored["project_id"],
            idempotency_key=stored["idempotency_key"],
            revision_pin=stored["revision_pin"],
            timeline_digest=stored["timeline_digest"],
            is_valid=bool(stored["is_valid"]),
            decision=stored["decision"],
            steps=tuple(stored["steps"]),
            payload_hash=stored["payload_hash"],
        )
