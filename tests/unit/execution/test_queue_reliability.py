"""The six queue-reliability closures, exercised against real SQLite and real files.

Every test here builds a real WAL database with the production connection
factory (``sqlite3.connect``) — nothing about the schema, the ``CHECK``
constraints, the ``flock`` or the atomic rename is mocked, because those *are*
the properties the findings asked for.  The one thing that is injected is the
clock, so liveness decisions are deterministic rather than timing-dependent.
"""

from __future__ import annotations

import errno
import fcntl
import os
import sqlite3
from pathlib import Path

import pytest

from nexus_ai_agent.execution.queue_reliability import (
    CONNECTION_PRAGMAS,
    AmbiguousHeartbeatTakeoverError,
    AttemptPublishError,
    AttemptScopedRenderPublisher,
    CancellationContractError,
    DurableQueueState,
    HeartbeatLivenessError,
    InFlightSchemaInvariantStore,
    InFlightSchemaViolationError,
    LiveWorkerTakeoverForbiddenError,
    QuarantineRetentionError,
    QuarantineRetentionGovernor,
    QueueCancellationBoundaryCoordinator,
    QueueHeartbeatLivenessMonitor,
    QueueReliabilityError,
    SingleOwnerQueueStartupGuard,
    SingleOwnerStartupConflictError,
    StaleAttemptPublishError,
)

SECOND = 1_000_000_000
T0 = 1_700_000_000_000_000_000


class Clock:
    """A hand-held nanosecond clock."""

    def __init__(self, start: int = T0) -> None:
        self.now = start

    def __call__(self) -> int:
        return self.now

    def advance(self, delta: int) -> int:
        self.now += delta
        return self.now


@pytest.fixture()
def queue_state(tmp_path: Path) -> DurableQueueState:
    state = DurableQueueState(
        lambda: sqlite3.connect(tmp_path / "queue.sqlite3"),
        integrity_errors=(sqlite3.IntegrityError,),
        clock_ns=Clock(),
    )
    state.open()
    yield state
    state.close()


@pytest.fixture()
def store(queue_state: DurableQueueState) -> InFlightSchemaInvariantStore:
    return InFlightSchemaInvariantStore(queue_state)


# --------------------------------------------------------------------------- #
# DurableQueueState — the durability contract itself
# --------------------------------------------------------------------------- #
def test_helpers_reject_empty_and_non_string_values() -> None:
    from nexus_ai_agent.execution.queue_reliability import _safe_component

    for bad in ("", "..", "a/b", "a b"):
        with pytest.raises(AttemptPublishError):
            _safe_component(bad, field_name="job_id")
    with pytest.raises(AttemptPublishError):
        _safe_component(17, field_name="job_id")  # type: ignore[arg-type]
    assert _safe_component("ok.name-1", field_name="job_id") == "ok.name-1"


def test_digest_helper_refuses_a_non_regular_file(tmp_path: Path) -> None:
    from nexus_ai_agent.execution.queue_reliability import _sha256_file

    directory = tmp_path / "a-directory"
    directory.mkdir()
    with pytest.raises(AttemptPublishError):
        _sha256_file(directory)


def test_boot_id_and_pid_helpers_are_total(monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_ai_agent.execution import queue_reliability as module

    assert module._read_boot_id()  # type: ignore[attr-defined]
    assert module._pid_alive(0) is False  # type: ignore[attr-defined]
    assert module._pid_alive(os.getpid()) is True  # type: ignore[attr-defined]
    assert module._pid_alive(2**31 - 1) is False  # type: ignore[attr-defined]

    class Unreadable:
        def read_text(self, encoding: str) -> str:
            raise OSError("no /proc here")

    monkeypatch.setattr(module, "_BOOT_ID_PATH", Unreadable())
    assert module._read_boot_id() == "unknown-boot"  # type: ignore[attr-defined]


def test_pid_probe_treats_permission_denied_as_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_ai_agent.execution import queue_reliability as module

    def denied(_pid: int, _signal: int) -> None:
        raise PermissionError(errno.EPERM, "not yours")

    monkeypatch.setattr(os, "kill", denied)
    assert module._pid_alive(4242) is True  # type: ignore[attr-defined]


def test_heartbeat_timeout_is_readable(monitored) -> None:
    monitor, _clock = monitored
    assert monitor.heartbeat_timeout_ns == 10 * SECOND


def test_pragmas_are_the_declared_durability_contract(tmp_path: Path) -> None:
    assert CONNECTION_PRAGMAS == (
        "PRAGMA journal_mode=WAL",
        "PRAGMA synchronous=FULL",
        "PRAGMA foreign_keys=ON",
        "PRAGMA busy_timeout=5000",
    )
    state = DurableQueueState(
        lambda: sqlite3.connect(tmp_path / "q.sqlite3"),
        integrity_errors=(sqlite3.IntegrityError,),
    )
    with state.transaction() as connection:
        journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
        synchronous = connection.execute("PRAGMA synchronous").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
        busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
    assert journal.upper() == "WAL"
    assert synchronous == 2  # FULL
    assert foreign_keys == 1
    assert busy_timeout == 5000


def test_closed_state_refuses_every_transaction(queue_state: DurableQueueState) -> None:
    queue_state.close()
    with pytest.raises(QueueReliabilityError):
        with queue_state.transaction():
            pass


def test_context_manager_opens_and_closes(tmp_path: Path) -> None:
    state = DurableQueueState(
        lambda: sqlite3.connect(tmp_path / "q.sqlite3"),
        integrity_errors=(sqlite3.IntegrityError,),
    )
    with state as opened:
        assert opened.get_row("missing") is None
    with pytest.raises(QueueReliabilityError):
        state.get_row("missing")


def test_transaction_rolls_back_on_failure(queue_state: DurableQueueState) -> None:
    with pytest.raises(RuntimeError):
        with queue_state.transaction() as connection:
            connection.execute(
                "INSERT INTO queue_state (job_id, status) VALUES ('rolled-back', 'QUEUED')"
            )
            raise RuntimeError("boom")
    assert queue_state.get_row("rolled-back") is None


# --------------------------------------------------------------------------- #
# task-259 — schema-level in-flight invariants
# --------------------------------------------------------------------------- #
def test_in_flight_row_needs_full_provenance(store: InFlightSchemaInvariantStore) -> None:
    store.enqueue("job-a")
    store.claim_in_flight(
        "job-a", attempt_id="att-1", attempt_epoch=1, worker_id="w1", started_at_ns=T0
    )
    row = store.get("job-a")
    assert row is not None
    assert row["status"] == "IN_FLIGHT"
    assert row["attempt_epoch"] == 1
    assert row["fencing_epoch"] == 1


@pytest.mark.parametrize(
    ("attempt_id", "attempt_epoch", "worker_id", "started_at_ns"),
    [
        ("", 1, "w1", T0),  # empty attempt id
        ("att-1", 0, "w1", T0),  # epoch below 1
        ("att-1", 1, "", T0),  # empty worker id
        ("att-1", 1, "w1", None),  # no start instant
        ("att-1", 1, "w1", 0),  # start instant must be > 0
    ],
)
def test_schema_rejects_an_illegal_in_flight_row(
    store: InFlightSchemaInvariantStore,
    attempt_id: str,
    attempt_epoch: int,
    worker_id: str,
    started_at_ns: int | None,
) -> None:
    store.enqueue("job-b")
    with pytest.raises(InFlightSchemaViolationError):
        store.claim_in_flight(
            "job-b",
            attempt_id=attempt_id,
            attempt_epoch=attempt_epoch,
            worker_id=worker_id,
            started_at_ns=started_at_ns,  # type: ignore[arg-type]
        )
    row = store.get("job-b")
    assert row is not None and row["status"] == "QUEUED"


def test_schema_error_is_also_a_queue_reliability_error(
    store: InFlightSchemaInvariantStore,
) -> None:
    store.enqueue("job-c")
    with pytest.raises(QueueReliabilityError):
        store.claim_in_flight(
            "job-c", attempt_id="a", attempt_epoch=-3, worker_id="w", started_at_ns=T0
        )


def test_enqueue_twice_keeps_one_row(tmp_path: Path) -> None:
    state = DurableQueueState(
        lambda: sqlite3.connect(tmp_path / "q.sqlite3"),
        integrity_errors=(sqlite3.IntegrityError,),
    )
    with state:
        store = InFlightSchemaInvariantStore(state)
        store.enqueue("job-d", nominal_duration_ns=5)
        store.enqueue("job-d", nominal_duration_ns=99)
        with pytest.raises(ValueError):
            store.enqueue("job-e", nominal_duration_ns=-1)
        row = store.get("job-d")
    assert row is not None
    assert row["nominal_duration_ns"] == 5


def test_a_heartbeat_cannot_record_an_unknown_state(
    queue_state: DurableQueueState, store: InFlightSchemaInvariantStore
) -> None:
    """The schema is the last line of defence for the heartbeat vocabulary."""
    store.enqueue("job-f")
    with pytest.raises(sqlite3.IntegrityError):
        with queue_state.transaction() as connection:
            connection.execute(
                "UPDATE queue_state SET heartbeat_state = 'ZOMBIE' WHERE job_id = 'job-f'"
            )


# --------------------------------------------------------------------------- #
# task-263 — single-owner startup guard
# --------------------------------------------------------------------------- #
def test_first_acquire_takes_epoch_one(queue_state: DurableQueueState, tmp_path: Path) -> None:
    guard = SingleOwnerQueueStartupGuard(queue_state, tmp_path / "owner.lock", owner_pid=4242)
    assert guard.acquire(acquired_at_ns=T0) == 1
    assert guard.owner_epoch == 1
    guard.release(released_at_ns=T0 + 1)
    assert guard.owner_epoch == 0


def test_second_instance_conflicts_through_the_os_lock(
    queue_state: DurableQueueState, tmp_path: Path
) -> None:
    lock = tmp_path / "owner.lock"
    first = SingleOwnerQueueStartupGuard(queue_state, lock, owner_pid=4242)
    first.acquire(acquired_at_ns=T0)
    second = SingleOwnerQueueStartupGuard(queue_state, lock, owner_pid=4343)
    with pytest.raises(SingleOwnerStartupConflictError):
        second.acquire(acquired_at_ns=T0 + 1)
    assert second.owner_epoch == 0
    first.release(released_at_ns=T0 + 2)


def test_live_lease_from_another_process_conflicts_even_without_the_lock(
    queue_state: DurableQueueState, tmp_path: Path
) -> None:
    """The durable lease is the second layer: a live owner blocks a re-acquire."""
    lock = tmp_path / "owner.lock"
    first = SingleOwnerQueueStartupGuard(queue_state, lock, owner_pid=4242)
    first.acquire(acquired_at_ns=T0)
    first.release(released_at_ns=T0 + 1)

    # Simulate a live owner that still holds the lease (crash before release).
    with queue_state.transaction() as connection:
        connection.execute(
            "UPDATE queue_owner_lease SET owner_pid = ?, owner_boot_id = ?, released_at_ns = NULL",
            (9999, "other-boot"),
        )
    alive = SingleOwnerQueueStartupGuard(
        queue_state, lock, owner_pid=4242, owner_boot_id="boot-a", pid_alive=lambda pid: pid == 9999
    )
    with pytest.raises(SingleOwnerStartupConflictError):
        alive.acquire(acquired_at_ns=T0 + 2)

    dead = SingleOwnerQueueStartupGuard(
        queue_state, lock, owner_pid=4242, owner_boot_id="boot-a", pid_alive=lambda _pid: False
    )
    assert dead.acquire(acquired_at_ns=T0 + 3) == 2
    dead.release(released_at_ns=T0 + 4)


def test_release_is_idempotent(queue_state: DurableQueueState, tmp_path: Path) -> None:
    guard = SingleOwnerQueueStartupGuard(queue_state, tmp_path / "owner.lock", owner_pid=1)
    guard.release()  # never acquired: a no-op, not an error
    guard.acquire(acquired_at_ns=T0)
    guard.release(released_at_ns=T0 + 1)
    guard.release(released_at_ns=T0 + 2)


def test_context_manager_releases_the_lock(queue_state: DurableQueueState, tmp_path: Path) -> None:
    lock = tmp_path / "owner.lock"
    with SingleOwnerQueueStartupGuard(queue_state, lock, owner_pid=77) as guard:
        assert guard.owner_epoch == 1
        assert lock.exists()
    after = SingleOwnerQueueStartupGuard(queue_state, lock, owner_pid=78)
    assert after.acquire(acquired_at_ns=T0 + 10) == 2
    after.release(released_at_ns=T0 + 11)


def test_unexpected_lock_error_propagates(
    queue_state: DurableQueueState, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = SingleOwnerQueueStartupGuard(queue_state, tmp_path / "owner.lock", owner_pid=1)
    real_flock = fcntl.flock

    def explode(fd: int, operation: int) -> None:
        raise OSError(errno.EIO, "disk gone")

    monkeypatch.setattr(fcntl, "flock", explode)
    with pytest.raises(OSError):
        guard.acquire(acquired_at_ns=T0)
    monkeypatch.setattr(fcntl, "flock", real_flock)


def test_lock_file_is_opened_nofollow(queue_state: DurableQueueState, tmp_path: Path) -> None:
    """A symlinked lock path is refused rather than followed (Invariant 14)."""
    target = tmp_path / "real.lock"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "owner.lock"
    os.symlink(target, link)
    guard = SingleOwnerQueueStartupGuard(queue_state, link, owner_pid=1)
    with pytest.raises(OSError):
        guard.acquire(acquired_at_ns=T0)


# --------------------------------------------------------------------------- #
# task-256 — heartbeat liveness
# --------------------------------------------------------------------------- #
@pytest.fixture()
def monitored(
    queue_state: DurableQueueState, store: InFlightSchemaInvariantStore
) -> tuple[QueueHeartbeatLivenessMonitor, Clock]:
    clock = Clock()
    store.enqueue("slow-job", nominal_duration_ns=SECOND)
    store.claim_in_flight(
        "slow-job", attempt_id="att-1", attempt_epoch=1, worker_id="w1", started_at_ns=T0
    )
    monitor = QueueHeartbeatLivenessMonitor(
        queue_state, heartbeat_timeout_ns=10 * SECOND, clock_ns=clock
    )
    return monitor, clock


def test_rule_a_slow_worker_with_a_fresh_heartbeat_is_never_hijacked(
    monitored: tuple[QueueHeartbeatLivenessMonitor, Clock],
) -> None:
    monitor, clock = monitored
    clock.advance(5 * SECOND)
    monitor.record_heartbeat("slow-job")
    clock.advance(3 * SECOND)  # well past the nominal duration, heartbeat fresh
    with pytest.raises(LiveWorkerTakeoverForbiddenError) as excinfo:
        monitor.attempt_takeover("slow-job", new_attempt_id="att-2", worker_id="w2")
    assert "exceeded its nominal duration" in str(excinfo.value)
    row = monitor._state.get_row("slow-job")  # noqa: SLF001 - white-box assertion
    assert row is not None and row["attempt_epoch"] == 1


def test_rule_a_still_refuses_before_the_nominal_duration(
    monitored: tuple[QueueHeartbeatLivenessMonitor, Clock],
) -> None:
    monitor, clock = monitored
    monitor.record_heartbeat("slow-job")
    clock.advance(SECOND)
    with pytest.raises(LiveWorkerTakeoverForbiddenError):
        monitor.attempt_takeover("slow-job", new_attempt_id="att-2", worker_id="w2")


def test_rule_b_unknown_upgrade_heartbeat_is_fail_closed(
    monitored: tuple[QueueHeartbeatLivenessMonitor, Clock],
) -> None:
    monitor, clock = monitored
    monitor.mark_unknown_upgrade("slow-job")
    clock.advance(60 * SECOND)
    with pytest.raises(AmbiguousHeartbeatTakeoverError):
        monitor.attempt_takeover("slow-job", new_attempt_id="att-2", worker_id="w2")


def test_rule_b_missing_heartbeat_is_fail_closed(
    monitored: tuple[QueueHeartbeatLivenessMonitor, Clock],
) -> None:
    monitor, clock = monitored
    clock.advance(60 * SECOND)
    liveness = monitor.evaluate("slow-job")
    assert liveness.state == "UNKNOWN"
    assert liveness.takeover_permitted is False
    with pytest.raises(AmbiguousHeartbeatTakeoverError):
        monitor.attempt_takeover("slow-job", new_attempt_id="att-2", worker_id="w2")


def test_rule_b_explicitly_expired_heartbeat_is_fail_closed(
    monitored: tuple[QueueHeartbeatLivenessMonitor, Clock],
) -> None:
    monitor, clock = monitored
    monitor.record_heartbeat("slow-job")
    monitor.mark_expired("slow-job")
    clock.advance(60 * SECOND)
    assert monitor.evaluate("slow-job").state == "EXPIRED"
    with pytest.raises(AmbiguousHeartbeatTakeoverError):
        monitor.attempt_takeover("slow-job", new_attempt_id="att-2", worker_id="w2")


def test_rule_c_stale_heartbeat_permits_takeover_with_an_epoch_bump(
    monitored: tuple[QueueHeartbeatLivenessMonitor, Clock],
) -> None:
    monitor, clock = monitored
    monitor.record_heartbeat("slow-job")
    clock.advance(11 * SECOND)  # beyond the timeout
    liveness = monitor.evaluate("slow-job")
    assert liveness.state == "STALE" and liveness.takeover_permitted is True
    receipt = monitor.attempt_takeover("slow-job", new_attempt_id="att-2", worker_id="w2")
    assert receipt.previous_attempt_id == "att-1"
    assert receipt.attempt_epoch == 2
    assert receipt.fenced_at_ns == clock.now
    row = monitor._state.get_row("slow-job")  # noqa: SLF001
    assert row is not None
    assert row["attempt_id"] == "att-2" and row["attempt_epoch"] == 2


def test_heartbeat_writes_advance_the_sequence(
    monitored: tuple[QueueHeartbeatLivenessMonitor, Clock],
) -> None:
    monitor, clock = monitored
    assert monitor.record_heartbeat("slow-job") == 1
    clock.advance(SECOND)
    assert monitor.record_heartbeat("slow-job") == 2
    assert monitor.mark_expired("slow-job") == 3


def test_heartbeat_errors_are_typed(
    queue_state: DurableQueueState, store: InFlightSchemaInvariantStore, tmp_path: Path
) -> None:
    monitor = QueueHeartbeatLivenessMonitor(
        queue_state, heartbeat_timeout_ns=SECOND, clock_ns=Clock()
    )
    with pytest.raises(HeartbeatLivenessError):
        monitor.record_heartbeat("ghost")
    with pytest.raises(HeartbeatLivenessError):
        monitor.mark_unknown_upgrade("ghost")
    with pytest.raises(HeartbeatLivenessError):
        monitor.mark_expired("ghost")
    with pytest.raises(HeartbeatLivenessError):
        monitor.evaluate("ghost")
    with pytest.raises(HeartbeatLivenessError):
        monitor.attempt_takeover("ghost", new_attempt_id="a", worker_id="w")
    store.enqueue("idle")
    with pytest.raises(HeartbeatLivenessError):
        monitor.record_heartbeat("idle")  # not in flight
    with pytest.raises(HeartbeatLivenessError):
        monitor.attempt_takeover("idle", new_attempt_id="a", worker_id="w")
    store.enqueue("beat")
    store.claim_in_flight("beat", attempt_id="a", attempt_epoch=1, worker_id="w", started_at_ns=T0)
    with pytest.raises(HeartbeatLivenessError):
        monitor.mark_expired("beat")  # nothing to expire yet
    with pytest.raises(ValueError):
        QueueHeartbeatLivenessMonitor(queue_state, heartbeat_timeout_ns=0)


def test_terminal_and_queued_jobs_classify_honestly(
    monitored: tuple[QueueHeartbeatLivenessMonitor, Clock],
    store: InFlightSchemaInvariantStore,
) -> None:
    monitor, _clock = monitored
    store.enqueue("waiting")
    assert monitor.evaluate("waiting").state == "NOT_RUNNING"
    with monitor._state.transaction() as connection:  # noqa: SLF001
        connection.execute("UPDATE queue_state SET status = 'FAILED' WHERE job_id = 'slow-job'")
    assert monitor.evaluate("slow-job").state == "TERMINAL"


# --------------------------------------------------------------------------- #
# task-255 — attempt-scoped publication
# --------------------------------------------------------------------------- #
@pytest.fixture()
def publishing(
    queue_state: DurableQueueState, store: InFlightSchemaInvariantStore, tmp_path: Path
) -> tuple[AttemptScopedRenderPublisher, Clock]:
    clock = Clock()
    store.enqueue("render-job")
    store.claim_in_flight(
        "render-job", attempt_id="att-1", attempt_epoch=1, worker_id="w1", started_at_ns=T0
    )
    publisher = AttemptScopedRenderPublisher(
        queue_state,
        staging_root=tmp_path / "staging",
        final_root=tmp_path / "final",
        clock_ns=clock,
    )
    return publisher, clock


def test_publication_is_atomic_and_recorded(
    publishing: tuple[AttemptScopedRenderPublisher, Clock], tmp_path: Path
) -> None:
    publisher, _clock = publishing
    staged = publisher.stage_candidate(
        "render-job", attempt_id="att-1", attempt_epoch=1, name="out.png", payload=b"frames"
    )
    assert staged.path.read_bytes() == b"frames"
    published = publisher.publish_rendered_artifact(
        "render-job",
        staged=staged,
        final_relative_path="out.png",
        expected_sha256=staged.sha256_hex,
    )
    assert published.final_path == (tmp_path / "final" / "out.png").resolve()
    assert not staged.path.exists()
    assert published.final_path.read_bytes() == b"frames"


def test_stale_attempt_cannot_publish(
    publishing: tuple[AttemptScopedRenderPublisher, Clock], tmp_path: Path
) -> None:
    publisher, _clock = publishing
    stale = publisher.stage_candidate(
        "render-job", attempt_id="att-old", attempt_epoch=1, name="old.png", payload=b"old"
    )
    with publisher._state.transaction() as connection:  # noqa: SLF001 - simulate takeover
        connection.execute(
            "UPDATE queue_state SET attempt_id = 'att-new', attempt_epoch = 2 WHERE job_id = ?",
            ("render-job",),
        )
    with pytest.raises(StaleAttemptPublishError) as excinfo:
        publisher.publish_rendered_artifact(
            "render-job",
            staged=stale,
            final_relative_path="old.png",
            expected_sha256=stale.sha256_hex,
        )
    assert excinfo.value.reason == "STALE_ATTEMPT"
    assert not (tmp_path / "final" / "old.png").exists()
    assert not stale.path.exists()


def test_cancelled_job_blocks_publication_and_is_fenced(
    publishing: tuple[AttemptScopedRenderPublisher, Clock], queue_state: DurableQueueState
) -> None:
    publisher, _clock = publishing
    staged = publisher.stage_candidate(
        "render-job", attempt_id="att-1", attempt_epoch=1, name="c.png", payload=b"c"
    )
    with queue_state.transaction() as connection:
        connection.execute(
            "UPDATE queue_state SET cancel_requested = 1 WHERE job_id = 'render-job'"
        )
    with pytest.raises(StaleAttemptPublishError) as excinfo:
        publisher.publish_rendered_artifact(
            "render-job",
            staged=staged,
            final_relative_path="c.png",
            expected_sha256=staged.sha256_hex,
        )
    assert excinfo.value.reason == "CANCELLED"
    row = queue_state.get_row("render-job")
    assert row is not None and row["status"] == "CANCELLED_FENCED"


def test_not_in_flight_and_unknown_job_are_refused(
    publishing: tuple[AttemptScopedRenderPublisher, Clock], queue_state: DurableQueueState
) -> None:
    publisher, _clock = publishing
    staged = publisher.stage_candidate(
        "render-job", attempt_id="att-1", attempt_epoch=1, name="x.png", payload=b"x"
    )
    with queue_state.transaction() as connection:
        connection.execute("UPDATE queue_state SET status = 'QUEUED' WHERE job_id = 'render-job'")
    with pytest.raises(StaleAttemptPublishError) as excinfo:
        publisher.publish_rendered_artifact(
            "render-job",
            staged=staged,
            final_relative_path="x.png",
            expected_sha256=staged.sha256_hex,
        )
    assert excinfo.value.reason == "NOT_IN_FLIGHT"

    other = publisher.stage_candidate(
        "render-job", attempt_id="att-1", attempt_epoch=1, name="y.png", payload=b"y"
    )
    with pytest.raises(StaleAttemptPublishError) as excinfo:
        publisher.publish_rendered_artifact(
            "ghost-job", staged=other, final_relative_path="y.png", expected_sha256=other.sha256_hex
        )
    assert excinfo.value.reason == "UNKNOWN_JOB"


def test_digest_mismatch_is_refused_before_the_row_is_consulted(
    publishing: tuple[AttemptScopedRenderPublisher, Clock], tmp_path: Path
) -> None:
    publisher, _clock = publishing
    staged = publisher.stage_candidate(
        "render-job", attempt_id="att-1", attempt_epoch=1, name="d.png", payload=b"payload"
    )
    with pytest.raises(StaleAttemptPublishError) as excinfo:
        publisher.publish_rendered_artifact(
            "render-job", staged=staged, final_relative_path="d.png", expected_sha256="0" * 64
        )
    assert excinfo.value.reason == "DIGEST_MISMATCH"
    assert not (tmp_path / "final" / "d.png").exists()


def test_publication_path_guards(publishing: tuple[AttemptScopedRenderPublisher, Clock]) -> None:
    publisher, _clock = publishing
    staged = publisher.stage_candidate(
        "render-job", attempt_id="att-1", attempt_epoch=1, name="p.png", payload=b"p"
    )
    with pytest.raises(AttemptPublishError):
        publisher.publish_rendered_artifact(
            "render-job",
            staged=staged,
            final_relative_path="/etc/passwd",
            expected_sha256=staged.sha256_hex,
        )
    with pytest.raises(AttemptPublishError):
        publisher.publish_rendered_artifact(
            "render-job",
            staged=staged,
            final_relative_path="../escape.png",
            expected_sha256=staged.sha256_hex,
        )
    with pytest.raises(AttemptPublishError):
        publisher.stage_candidate(
            "render-job", attempt_id="att-1", attempt_epoch=0, name="q.png", payload=b"q"
        )
    with pytest.raises(AttemptPublishError):
        publisher.stage_candidate(
            "render-job", attempt_id="att-1", attempt_epoch=1, name="a/b.png", payload=b"q"
        )


def test_publication_refuses_a_symlinked_final_path(
    publishing: tuple[AttemptScopedRenderPublisher, Clock], tmp_path: Path
) -> None:
    publisher, _clock = publishing
    staging_final = tmp_path / "final"
    staging_final.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, staging_final / "link")
    staged = publisher.stage_candidate(
        "render-job", attempt_id="att-1", attempt_epoch=1, name="s.png", payload=b"s"
    )
    with pytest.raises(AttemptPublishError):
        publisher.publish_rendered_artifact(
            "render-job",
            staged=staged,
            final_relative_path="link/s.png",
            expected_sha256=staged.sha256_hex,
        )
    assert not (outside / "s.png").exists()


def test_missing_staged_file_is_refused(
    publishing: tuple[AttemptScopedRenderPublisher, Clock],
) -> None:
    publisher, _clock = publishing
    staged = publisher.stage_candidate(
        "render-job", attempt_id="att-1", attempt_epoch=1, name="gone.png", payload=b"gone"
    )
    staged.path.unlink()
    with pytest.raises(AttemptPublishError):
        publisher.publish_rendered_artifact(
            "render-job",
            staged=staged,
            final_relative_path="gone.png",
            expected_sha256=staged.sha256_hex,
        )


def test_staging_refuses_a_symlinked_ancestor(
    publishing: tuple[AttemptScopedRenderPublisher, Clock], tmp_path: Path
) -> None:
    publisher, _clock = publishing
    root = tmp_path / "staging"
    root.mkdir(exist_ok=True)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    os.symlink(outside, root / "render-job")
    with pytest.raises(AttemptPublishError):
        publisher.attempt_directory("render-job", "att-1", 1)


# --------------------------------------------------------------------------- #
# task-262 — quarantine retention
# --------------------------------------------------------------------------- #
def _quarantine_file(root: Path, name: str, payload: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    path.write_bytes(payload)
    return path


def test_retention_never_evicts_a_forensic_hold(
    queue_state: DurableQueueState, tmp_path: Path
) -> None:
    governor = QuarantineRetentionGovernor(queue_state, quarantine_root=tmp_path / "q")
    held = governor.record_quarantine(
        _quarantine_file(tmp_path / "q", "held.bin", b"h" * 10),
        job_id="j1",
        attempt_id="a1",
        reason="tamper",
        quarantined_at_ns=T0,
        forensic_hold=True,
    )
    loose = governor.record_quarantine(
        _quarantine_file(tmp_path / "q", "loose.bin", b"l" * 10),
        job_id="j2",
        attempt_id="a2",
        reason="crash",
        quarantined_at_ns=T0 + 1,
    )
    report = governor.enforce_retention_policy(
        now_ns=T0 + 100, max_entries=0, max_total_bytes=0, min_retention_ns=0
    )
    assert report.evicted == (loose.quarantine_id,)
    assert report.retained == (held.quarantine_id,)
    assert report.bytes_reclaimed == 10
    assert held.file_path.exists(), "a forensic hold is never unlinked"


def test_retention_respects_the_minimum_age(queue_state: DurableQueueState, tmp_path: Path) -> None:
    governor = QuarantineRetentionGovernor(queue_state, quarantine_root=tmp_path / "q")
    young = governor.record_quarantine(
        _quarantine_file(tmp_path / "q", "young.bin", b"y"),
        job_id="j",
        attempt_id="a",
        reason="r",
        quarantined_at_ns=T0,
    )
    report = governor.enforce_retention_policy(
        now_ns=T0 + 10, max_entries=0, max_total_bytes=0, min_retention_ns=100
    )
    assert report.evicted == ()
    assert young.quarantine_id in report.retained
    assert young.file_path.exists()


def test_retention_is_oldest_first_and_byte_bounded(
    queue_state: DurableQueueState, tmp_path: Path
) -> None:
    governor = QuarantineRetentionGovernor(queue_state, quarantine_root=tmp_path / "q")
    entries = [
        governor.record_quarantine(
            _quarantine_file(tmp_path / "q", f"{index}.bin", b"x" * 10),
            job_id="j",
            attempt_id=str(index),
            reason="r",
            quarantined_at_ns=T0 + index,
        )
        for index in range(3)
    ]
    report = governor.enforce_retention_policy(
        now_ns=T0 + 1000, max_entries=10, max_total_bytes=15, min_retention_ns=0
    )
    assert report.evicted == (entries[0].quarantine_id, entries[1].quarantine_id)
    assert report.retained == (entries[2].quarantine_id,)
    assert entries[2].file_path.exists()
    assert not entries[0].file_path.exists()


def test_retention_is_a_no_op_when_within_bounds(
    queue_state: DurableQueueState, tmp_path: Path
) -> None:
    governor = QuarantineRetentionGovernor(queue_state, quarantine_root=tmp_path / "q")
    governor.record_quarantine(
        _quarantine_file(tmp_path / "q", "keep.bin", b"k"),
        job_id="j",
        attempt_id="a",
        reason="r",
        quarantined_at_ns=T0,
    )
    report = governor.enforce_retention_policy(
        now_ns=T0 + 1, max_entries=5, max_total_bytes=5, min_retention_ns=0
    )
    assert report.evicted == ()


def test_quarantine_record_validation(queue_state: DurableQueueState, tmp_path: Path) -> None:
    governor = QuarantineRetentionGovernor(queue_state, quarantine_root=tmp_path / "q")
    (tmp_path / "q").mkdir(parents=True, exist_ok=True)
    with pytest.raises(QuarantineRetentionError):
        governor.record_quarantine(
            tmp_path / "q" / "missing.bin",
            job_id="j",
            attempt_id="a",
            reason="r",
            quarantined_at_ns=T0,
        )
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"x")
    with pytest.raises(QuarantineRetentionError):
        governor.record_quarantine(
            outside, job_id="j", attempt_id="a", reason="r", quarantined_at_ns=T0
        )
    with pytest.raises(QuarantineRetentionError):
        governor.record_quarantine(
            _quarantine_file(tmp_path / "q", "noreason.bin", b"n"),
            job_id="j",
            attempt_id="a",
            reason="",
            quarantined_at_ns=T0,
        )
    link = tmp_path / "q" / "link.bin"
    os.symlink(outside, link)
    with pytest.raises(QuarantineRetentionError):
        governor.record_quarantine(
            link, job_id="j", attempt_id="a", reason="r", quarantined_at_ns=T0
        )
    with pytest.raises(QuarantineRetentionError):
        governor.enforce_retention_policy(
            now_ns=T0, max_entries=-1, max_total_bytes=0, min_retention_ns=0
        )


def test_retention_refuses_a_symlinked_eviction_target(
    queue_state: DurableQueueState, tmp_path: Path
) -> None:
    governor = QuarantineRetentionGovernor(queue_state, quarantine_root=tmp_path / "q")
    path = _quarantine_file(tmp_path / "q", "swap.bin", b"s")
    entry = governor.record_quarantine(
        path, job_id="j", attempt_id="a", reason="r", quarantined_at_ns=T0
    )
    outside = tmp_path / "victim.bin"
    outside.write_bytes(b"v")
    os.unlink(path)
    os.symlink(outside, path)
    with pytest.raises(QuarantineRetentionError):
        governor.enforce_retention_policy(
            now_ns=T0 + 100, max_entries=0, max_total_bytes=0, min_retention_ns=0
        )
    assert outside.exists()
    assert entry.quarantine_id  # the record is still there, refusing to act


# --------------------------------------------------------------------------- #
# task-261 — two-stage cancellation
# --------------------------------------------------------------------------- #
def test_pre_dispatch_cancellation_is_terminal(
    queue_state: DurableQueueState, store: InFlightSchemaInvariantStore
) -> None:
    store.enqueue("queued-job")
    coordinator = QueueCancellationBoundaryCoordinator(queue_state, clock_ns=Clock())
    outcome = coordinator.cancel("queued-job")
    assert outcome.stage == "PRE_DISPATCH"
    assert outcome.status == "CANCELLED_PRE_DISPATCH"
    assert outcome.receipt is None
    row = queue_state.get_row("queued-job")
    assert row is not None and row["status"] == "CANCELLED_PRE_DISPATCH"
    with pytest.raises(CancellationContractError):
        coordinator.cancel("queued-job")


def test_in_flight_cancellation_fences_the_attempt(
    queue_state: DurableQueueState, store: InFlightSchemaInvariantStore
) -> None:
    store.enqueue("run-job")
    store.claim_in_flight(
        "run-job", attempt_id="att-1", attempt_epoch=1, worker_id="w", started_at_ns=T0
    )
    coordinator = QueueCancellationBoundaryCoordinator(queue_state, clock_ns=Clock())
    outcome = coordinator.cancel("run-job")
    assert outcome.stage == "IN_FLIGHT_FENCED"
    assert outcome.fencing_epoch == 2
    assert outcome.receipt is not None
    row = queue_state.get_row("run-job")
    assert row is not None
    assert row["cancel_requested"] == 1 and row["fencing_epoch"] == 2
    receipts = coordinator.receipts("run-job")
    assert len(receipts) == 1 and receipts[0].attempt_epoch == 1


def test_cancellation_of_an_unknown_job_is_refused(queue_state: DurableQueueState) -> None:
    coordinator = QueueCancellationBoundaryCoordinator(queue_state, clock_ns=Clock())
    with pytest.raises(CancellationContractError):
        coordinator.cancel("ghost")


def test_the_one_millisecond_later_publish_is_blocked(
    queue_state: DurableQueueState, store: InFlightSchemaInvariantStore, tmp_path: Path
) -> None:
    """The exact audit scenario: cancel, then the worker finishes and tries to publish."""
    store.enqueue("race-job")
    store.claim_in_flight(
        "race-job", attempt_id="att-1", attempt_epoch=1, worker_id="w", started_at_ns=T0
    )
    publisher = AttemptScopedRenderPublisher(
        queue_state,
        staging_root=tmp_path / "staging",
        final_root=tmp_path / "final",
        clock_ns=Clock(),
    )
    coordinator = QueueCancellationBoundaryCoordinator(queue_state, clock_ns=Clock())
    staged = publisher.stage_candidate(
        "race-job", attempt_id="att-1", attempt_epoch=1, name="race.png", payload=b"race"
    )
    coordinator.cancel("race-job")
    with pytest.raises(StaleAttemptPublishError):
        publisher.publish_rendered_artifact(
            "race-job",
            staged=staged,
            final_relative_path="race.png",
            expected_sha256=staged.sha256_hex,
        )
    row = queue_state.get_row("race-job")
    assert row is not None and row["status"] == "CANCELLED_FENCED"
    assert not (tmp_path / "final" / "race.png").exists()
