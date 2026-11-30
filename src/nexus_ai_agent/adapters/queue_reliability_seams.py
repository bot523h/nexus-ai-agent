"""The one production composition of the W1 queue-reliability stack.

:mod:`nexus_ai_agent.execution.queue_reliability` is deliberately
driver-injected and owns its own durable state (``queue_state``, the owner
lease, the quarantine ledger and the cancellation receipts). Without a
composition root it was reachable only from its unit tests and the L4
certification harness — implemented, but not callable by a running system.

This module is that composition root. It builds the stack on a *sidecar*
database next to the job queue (``<queue>.reliability.sqlite3``) so the seams
never touch a table the queue itself owns: the queue stays the single
authority for job rows, and this stack is the single authority for
liveness/cancellation/quarantine evidence.

It lives in ``adapters`` on purpose: ``execution`` must stay provider-neutral
(``tests/architecture/test_execution_boundary_enforcement.py`` forbids a
``sqlite3`` import there), so the *driver-injected* core stays in ``execution``
and this module is the one concrete composition that supplies the driver.

Everything here is opt-in. Constructing a seam creates the sidecar and nothing
else; a queue that never asks for one behaves exactly as before.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nexus_ai_agent.execution.queue_reliability import (
    AttemptScopedRenderPublisher,
    CancellationOutcome,
    DurableQueueState,
    HeartbeatLiveness,
    QuarantineRetentionGovernor,
    QueueCancellationBoundaryCoordinator,
    QueueHeartbeatLivenessMonitor,
    SingleOwnerQueueStartupGuard,
)

#: Sidecar suffix: one reliability database per job queue.
RELIABILITY_SUFFIX = ".reliability.sqlite3"

#: Default liveness window for a snapshot read (the queue's own lease TTL is the
#: caller's policy; this is only the observation default).
DEFAULT_HEARTBEAT_TIMEOUT_NS = 90 * 1_000_000_000


def reliability_db_path(queue_db_path: str | Path) -> Path:
    """The sidecar path that belongs to ``queue_db_path`` (never the queue itself)."""
    queue_path = Path(queue_db_path)
    return queue_path.with_name(queue_path.name + RELIABILITY_SUFFIX)


class QueueReliabilitySeams:
    """A constructed reliability stack over one sidecar database."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock_ns = clock_ns
        self.state = DurableQueueState(self._connect, clock_ns=clock_ns).open()

    # -- plumbing --------------------------------------------------------- #
    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)

    def __enter__(self) -> QueueReliabilitySeams:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.state.close()

    # -- stack accessors -------------------------------------------------- #
    def heartbeat_monitor(
        self, *, heartbeat_timeout_ns: int = DEFAULT_HEARTBEAT_TIMEOUT_NS
    ) -> QueueHeartbeatLivenessMonitor:
        return QueueHeartbeatLivenessMonitor(
            self.state, heartbeat_timeout_ns=heartbeat_timeout_ns, clock_ns=self.clock_ns
        )

    def cancellation_coordinator(self) -> QueueCancellationBoundaryCoordinator:
        return QueueCancellationBoundaryCoordinator(self.state, clock_ns=self.clock_ns)

    def quarantine_governor(self, quarantine_root: str | Path) -> QuarantineRetentionGovernor:
        return QuarantineRetentionGovernor(self.state, quarantine_root=quarantine_root)

    def startup_guard(self, lock_path: str | Path) -> SingleOwnerQueueStartupGuard:
        return SingleOwnerQueueStartupGuard(self.state, lock_path)

    def publisher(
        self, *, staging_root: str | Path, final_root: str | Path
    ) -> AttemptScopedRenderPublisher:
        return AttemptScopedRenderPublisher(
            self.state,
            staging_root=staging_root,
            final_root=final_root,
            clock_ns=self.clock_ns,
        )

    # -- production operations -------------------------------------------- #
    def liveness(
        self, job_id: str, *, heartbeat_timeout_ns: int = DEFAULT_HEARTBEAT_TIMEOUT_NS
    ) -> HeartbeatLiveness:
        """Classify one job's heartbeat from the durable record."""
        return self.heartbeat_monitor(heartbeat_timeout_ns=heartbeat_timeout_ns).evaluate(job_id)

    def request_cancellation(self, job_id: str) -> CancellationOutcome:
        """Apply the two-stage cancellation contract (typed refusal when illegal)."""
        return self.cancellation_coordinator().cancel(job_id)

    def snapshot(
        self, job_id: str, *, heartbeat_timeout_ns: int = DEFAULT_HEARTBEAT_TIMEOUT_NS
    ) -> dict[str, Any]:
        """Everything an operator needs about one job, as plain JSON-able data."""
        row = self.state.get_row(job_id)
        if row is None:
            # ``evaluate`` refuses an unknown job; a snapshot is an observation,
            # so an unknown job is reported, not raised.
            return {
                "job_id": job_id,
                "known": False,
                "status": None,
                "attempt_id": None,
                "attempt_epoch": None,
                "heartbeat_state": "NOT_RUNNING",
                "heartbeat_age_ns": None,
                "takeover_permitted": False,
                "cancel_requested": False,
                "fencing_epoch": None,
                "cancellation_receipts": [],
            }
        live = self.liveness(job_id, heartbeat_timeout_ns=heartbeat_timeout_ns)
        receipts = self.cancellation_coordinator().receipts(job_id)
        return {
            "job_id": job_id,
            "known": True,
            "status": row["status"],
            "attempt_id": row["attempt_id"],
            "attempt_epoch": row["attempt_epoch"],
            "heartbeat_state": live.state,
            "heartbeat_age_ns": live.age_ns,
            "takeover_permitted": live.takeover_permitted,
            "cancel_requested": bool(row["cancel_requested"]),
            "fencing_epoch": row["fencing_epoch"],
            "cancellation_receipts": [
                {
                    "receipt_id": receipt.receipt_id,
                    "attempt_id": receipt.attempt_id,
                    "attempt_epoch": receipt.attempt_epoch,
                    "fencing_epoch": receipt.fencing_epoch,
                    "requested_at_ns": receipt.requested_at_ns,
                }
                for receipt in receipts
            ],
        }


def seams_for_queue(
    queue_db_path: str | Path, *, clock_ns: Callable[[], int] = time.time_ns
) -> QueueReliabilitySeams:
    """Open the reliability seams that belong to ``queue_db_path``."""
    return QueueReliabilitySeams(reliability_db_path(queue_db_path), clock_ns=clock_ns)


__all__ = [
    "DEFAULT_HEARTBEAT_TIMEOUT_NS",
    "RELIABILITY_SUFFIX",
    "QueueReliabilitySeams",
    "reliability_db_path",
    "seams_for_queue",
]
