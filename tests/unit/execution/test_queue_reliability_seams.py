"""Production seams onto the W1 queue-reliability stack (opt-in, sidecar-only)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from nexus_ai_agent.adapters.in_process_job_queue import InProcessJobQueue
from nexus_ai_agent.adapters.queue_reliability_seams import (
    RELIABILITY_SUFFIX,
    QueueReliabilitySeams,
    reliability_db_path,
    seams_for_queue,
)
from nexus_ai_agent.execution.queue_reliability import (
    CancellationContractError,
    HeartbeatLivenessError,
    InFlightSchemaInvariantStore,
)

_NS = 1_700_000_000_000_000_000


class Clock:
    """Deterministic monotonic nanosecond clock."""

    def __init__(self, start: int = _NS) -> None:
        self._now = start

    def __call__(self) -> int:
        self._now += 1_000_000
        return self._now


def test_the_sidecar_never_collides_with_the_queue_database(tmp_path: Path) -> None:
    queue_db = tmp_path / "jobs.sqlite3"
    sidecar = reliability_db_path(queue_db)
    assert sidecar == tmp_path / f"jobs.sqlite3{RELIABILITY_SUFFIX}"
    assert sidecar != queue_db


def test_seams_are_opt_in_and_write_only_the_sidecar(tmp_path: Path) -> None:
    queue_db = tmp_path / "jobs.sqlite3"
    with seams_for_queue(queue_db, clock_ns=Clock()) as seams:
        assert seams.db_path == reliability_db_path(queue_db)
        assert seams.db_path.is_file()
        # The queue's own database was never created by opening a seam.
        assert not queue_db.exists()


def test_snapshot_reports_an_unknown_job_without_raising(tmp_path: Path) -> None:
    with seams_for_queue(tmp_path / "jobs.sqlite3", clock_ns=Clock()) as seams:
        snapshot = seams.snapshot("no-such-job")
    assert snapshot["job_id"] == "no-such-job"
    assert snapshot["known"] is False
    assert snapshot["status"] is None
    assert snapshot["heartbeat_state"] == "NOT_RUNNING"
    assert snapshot["cancellation_receipts"] == []


def test_in_flight_claim_is_visible_to_the_snapshot(tmp_path: Path) -> None:
    clock = Clock()
    with seams_for_queue(tmp_path / "jobs.sqlite3", clock_ns=clock) as seams:
        store = InFlightSchemaInvariantStore(seams.state)
        store.enqueue("job-1", nominal_duration_ns=10)
        store.claim_in_flight(
            "job-1",
            attempt_id="attempt-1",
            attempt_epoch=1,
            worker_id="worker-1",
            started_at_ns=clock(),
        )
        # A claim alone has no heartbeat yet, so liveness is honestly UNKNOWN
        # until the worker beats; only a recorded beat may read as ACTIVE.
        assert seams.snapshot("job-1")["heartbeat_state"] == "UNKNOWN"
        seams.heartbeat_monitor(heartbeat_timeout_ns=10**18).record_heartbeat("job-1")
        snapshot = seams.snapshot("job-1", heartbeat_timeout_ns=10**18)
    assert snapshot["known"] is True
    assert snapshot["status"] == "IN_FLIGHT"
    assert snapshot["attempt_id"] == "attempt-1"
    assert snapshot["attempt_epoch"] == 1
    assert snapshot["heartbeat_state"] == "ACTIVE"
    assert snapshot["takeover_permitted"] is False


def test_cancellation_is_fenced_and_recorded_for_the_snapshot(tmp_path: Path) -> None:
    clock = Clock()
    with seams_for_queue(tmp_path / "jobs.sqlite3", clock_ns=clock) as seams:
        store = InFlightSchemaInvariantStore(seams.state)
        store.enqueue("job-1")
        store.claim_in_flight(
            "job-1",
            attempt_id="attempt-1",
            attempt_epoch=1,
            worker_id="worker-1",
            started_at_ns=clock(),
        )
        outcome = seams.request_cancellation("job-1")
        snapshot = seams.snapshot("job-1")

    assert outcome.stage == "IN_FLIGHT_FENCED"
    # An in-flight cancel fences the attempt; the row itself stays IN_FLIGHT.
    assert outcome.status == "IN_FLIGHT"
    assert outcome.fencing_epoch == 2
    assert outcome.receipt is not None
    assert snapshot["status"] == "IN_FLIGHT"
    assert snapshot["cancel_requested"] is True
    assert snapshot["fencing_epoch"] == 2
    assert [receipt["receipt_id"] for receipt in snapshot["cancellation_receipts"]] == [
        outcome.receipt.receipt_id
    ]


def test_cancelling_an_unknown_job_refuses_with_a_typed_error(tmp_path: Path) -> None:
    with seams_for_queue(tmp_path / "jobs.sqlite3", clock_ns=Clock()) as seams:
        with pytest.raises(CancellationContractError):
            seams.request_cancellation("missing")


def test_a_closed_seam_refuses_further_work(tmp_path: Path) -> None:
    seams = seams_for_queue(tmp_path / "jobs.sqlite3", clock_ns=Clock())
    seams.close()
    with pytest.raises(Exception, match="closed"):
        seams.snapshot("job-1")


def test_the_queue_exposes_the_seams_without_touching_its_own_tables(
    tmp_path: Path,
) -> None:
    queue_db = tmp_path / "queue.sqlite3"
    queue = InProcessJobQueue(queue_db, handlers={}, artifact_verifiers={})
    snapshot = queue.reliability_snapshot("job-1")
    assert snapshot["known"] is False
    assert reliability_db_path(queue_db).is_file()
    with pytest.raises(CancellationContractError):
        queue.request_fenced_cancellation("job-1")

    # The sidecar is a separate database: it must not grow a queue table.
    with sqlite3.connect(reliability_db_path(queue_db)) as connection:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert "queue_state" in tables
    assert "nexus_job_queue" not in tables


def test_seams_expose_the_full_reliability_stack(tmp_path: Path) -> None:
    with QueueReliabilitySeams(tmp_path / "reliability.db", clock_ns=Clock()) as seams:
        with pytest.raises(HeartbeatLivenessError):
            seams.heartbeat_monitor().evaluate("nobody")
        assert seams.cancellation_coordinator().receipts("nobody") == ()
        governor = seams.quarantine_governor(tmp_path / "quarantine")
        assert governor.entries() == ()
        assert seams.startup_guard(tmp_path / "owner.lock").acquire() >= 1
        publisher = seams.publisher(
            staging_root=tmp_path / "staging", final_root=tmp_path / "final"
        )
        assert publisher.attempt_directory("job", "attempt", 1).is_dir()
