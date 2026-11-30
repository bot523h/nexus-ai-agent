"""Durable, application-owned background jobs for the Modular Monolith.

The queue deliberately has no broker, worker process, or external service. A
small SQLite table is the durable hand-off point; execution is scheduled on
the current asyncio event loop. A new process can call ``resume_pending``
to continue rows left pending, processing, or verifying by an earlier
process, or ``resume_pending_jobs`` (CLI/operator entry point) to requeue
only rows still sitting in ``pending``. Terminal states fan out to an
optional, strictly fail-safe completion hook (job-finished notifications).

Canonical lifecycle (task-178, failure taxonomy task-181):

    pending → processing → verifying → completed
                 │             │
                 ├─────────────┴──→ failed_retryable   (classified RETRYABLE)
                 ├─────────────┴──→ failed_terminal    (classified TERMINAL)
                 └─────────────┴──→ pending            (cancel/recover)

Every edge is a guarded, status-conditioned UPDATE (compare-and-set, never a
blind write) — and, after the reservation, **fenced**: the reservation is a
PENDING-only CAS that increments ``attempt`` and hands the new value back as
the execution's fencing token (``jobs.lifecycle.ExecutionClaim``); every
later worker-owned transition carries ``AND attempt = ?`` and returns
whether it committed.  A stale execution (cancelled, reclaimed by a takeover,
or a duplicate claim from a second process over the same sidecar) can no
longer complete, fail, reopen, publish or notify anything: its CAS returns
``False`` and the queue stops (``job_transition_rejected``).  Takeover is
explicit — ``resume_pending`` (startup recovery, optionally expiry-gated)
resets orphaned rows to ``pending``; there is no ``processing → processing``
re-claim.

For job types with a registered artifact verifier, a handler
result is NEVER trusted on its own: the queue moves the row to ``verifying``
and re-measures the claimed artifact independently (exists, size > 0,
sha256 recompute, expected-path containment, probe evidence for media).
Execution success + verification success = success eligibility.  For lanes
whose artifact destination lives outside the job workspace (``pdf_extract``)
the order is stage → verify → *ownership re-check* → **publish atomically
(previous artifact kept as a recoverable backup)** → **re-probe the published
bytes** → persist success (fenced CAS) → drop the backup (registered
:class:`ArtifactPublication`).  A refusal before publication retracts only
the staged temp; a refusal *after* publication (failed re-probe) restores the
previous published artifact byte-for-byte — or removes the refused bytes when
there was none — so a refused publication never leaves a worse world behind.

Failure semantics (task-181, GAP-A): a typed user failure
(``{"success": False, "error_code": ...}``) is a FAILURE of the job — the
queue classifies it and persists ``failed_retryable``/``failed_terminal``
with a ``typed_failure:<code>`` error (result payload preserved for the
notifier/audit).  Verification refusals persist
``verification_failed:<code>`` in a failure state the same way.  The two
failure states record the classifier's verdict
(``jobs/failure_semantics``); there is no retry scheduler — both are
terminal as implemented.  Rows without a registered verifier keep the
historical two-phase semantics otherwise unchanged.

Trace (task-181): every event emitted while a job runs is bound to its
``job_id`` (structlog contextvars — the worker's events carry it
automatically) and the queue's own lifecycle lines name it explicitly.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import sqlite3
import threading
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import structlog

from nexus_ai_agent.adapters.queue_reliability_seams import QueueReliabilitySeams, seams_for_queue
from nexus_ai_agent.application.execution_context import _current_claim
from nexus_ai_agent.application.execution_context import (
    current_execution_claim as current_execution_claim,
)
from nexus_ai_agent.application.execution_context import (
    get_current_execution_claim as get_current_execution_claim,
)
from nexus_ai_agent.application.ports.job_queue import JobStatus
from nexus_ai_agent.jobs.creative_passport import (
    CREATIVE_RENDER_JOB_TYPE,
    CreativeEvidenceTooLargeError,
    CreativePassportError,
    CreativeRequestConflictError,
    FileSnapshot,
    RequestIdentity,
    archive_trim_evidence,
    canonical_json,
    capture_trim_source,
    is_timeline_trim_request,
    passport_json,
    reverify_stored_passport,
)
from nexus_ai_agent.jobs.creative_passport import (
    attempt_id as creative_attempt_id,
)
from nexus_ai_agent.jobs.creative_passport import (
    request_identity as build_request_identity,
)
from nexus_ai_agent.jobs.failure_semantics import (
    FailureClass,
    classify_exception,
    classify_typed_code,
    classify_verification_reason,
    failure_code_of,
    failure_status,
    typed_failure_error,
)
from nexus_ai_agent.jobs.lifecycle import ExecutionClaim, parse_job_status
from nexus_ai_agent.jobs.verification import VerificationOutcome
from nexus_ai_agent.provenance.models import (
    CausalEvent,
    EventKind,
    JobFacts,
    digest_of,
    sha256_hex,
)
from nexus_ai_agent.provenance.observer import CausalObserver
from nexus_ai_agent.provenance.outbox import (
    OUTBOX_EVENT_ATTEMPT_RESERVED,
    OUTBOX_EVENT_ATTEMPT_SUPERSEDED,
    OUTBOX_EVENT_ATTEMPT_VERIFIED,
    OUTBOX_EVENT_JOB_COMPLETED,
    OUTBOX_EVENT_JOB_FAILED,
    ProvenanceOutboxStore,
    ensure_outbox_schema,
    insert_outbox_event_tx,
)

JobHandler = Callable[[dict[str, object]], Awaitable[dict[str, object]]]
JobCompletionHook = Callable[["JobCompletion"], Awaitable[None]]

# Re-exported for callers of this adapter: the execution claim of the handler
# currently running (``ExecutionClaim`` above, ``current_execution_claim`` and
# ``get_current_execution_claim`` from ``application.execution_context``).
# The context is installed only for the handler invocation. It propagates
# through ``asyncio.to_thread``, but is evidence of the minted token, not
# proof of current ownership: side effects still require the queue's durable
# ownership check.


try:  # pragma: no cover - import success, not a test, selects the backend
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

#: Whether ``fcntl`` is importable here.  ``bool(...)`` keeps this a plain
#: ``bool`` so a static checker cannot fold the non-POSIX branch away and then
#: report the guard itself as dead code.
_HAS_FCNTL: bool = bool(fcntl)


def _pid_alive(pid: int) -> bool:
    """Check if a process is alive (best-effort, cross-platform).

    **Diagnostics only.**  This is never treated as proof of lock ownership:
    PIDs are recycled, so a live PID may name a different process than the
    recorded owner and a dead PID may be the *new* owner of a recycled number.
    Exclusive ownership is proved by :func:`_lock_descriptor`, never by this.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but not ours
    except OSError:  # pragma: no cover - platform-specific kill() failure
        return False
    return True


class QueueOwnershipError(RuntimeError):
    """Raised when another process already owns this queue.

    Exclusive ownership is an **operating-system-managed advisory lock** on a
    single rendezvous file (``fcntl.flock`` with ``LOCK_EX | LOCK_NB``).  A
    platform without ``fcntl`` fails closed rather than degrading to a weaker
    mechanism.  The lock lives on an open file
    descriptor held by the owning process, so the kernel releases it when that
    process dies — there is no stale-lock reclamation step, therefore no
    stale-detection/deletion race and no PID-reuse hazard.

    The ownership invariant, in one sentence: *at most one live process holds
    the exclusive lock on the sidecar's rendezvous inode, and a process holds
    it for exactly the interval between :meth:`acquire_ownership` and
    :meth:`shutdown` (or its own death).*

    A second process attempting to acquire the same lock receives this error
    and must not start recovery or execute anything.
    """


class InvalidHeartbeatStateError(RuntimeError):
    """Raised when heartbeat or lease-TTL state is invalid or clock rolled back."""


class StaleAttemptOwnershipError(RuntimeError):
    """Raised when takeover is refused (missing, non-RUNNING, or still fresh)."""


class FencedAttemptCommitError(RuntimeError):
    """Raised when a superseded or non-owning worker attempts publication or commit."""


@dataclass(frozen=True)
class AttemptLeaseRecord:
    """Durable attempt lease and monotonic epoch record."""

    job_id: str
    attempt_id: str
    attempt_epoch: int
    worker_id: str
    status: str
    heartbeat_at_s: float | None
    lease_ttl_s: float
    started_at: str
    updated_at: str


def _validate_finite_positive(value: object, *, name: str) -> float:
    """Require a finite positive float for epoch/TTL timing values (fail closed)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidHeartbeatStateError(f"{name} must be a finite positive number, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise InvalidHeartbeatStateError(f"{name} must be finite and > 0.0, got {value!r}")
    return numeric


#: Suffix of the rendezvous file that backs the queue's exclusive lock.
_LOCK_FILE_SUFFIX = ".lock"


def _require_posix_locking() -> None:
    """Fail closed when this platform has no OS-managed advisory lock.

    NEXUS targets Linux (Dockerfile, Koyeb, every CI job runs
    ``ubuntu-latest``), where ``fcntl.flock`` gives the property the ownership
    invariant needs: the lock belongs to the open file description and the
    kernel drops it when the owner dies.

    A platform without ``fcntl`` gets **no** queue ownership rather than a
    weaker substitute.  Silently degrading to a lock-file/PID scheme is exactly
    the failure this module was fixed to remove, and an untested Windows
    ``msvcrt`` branch would be code nobody runs.  Ownership is mandatory, so
    the honest outcome is a refusal to start.
    """
    if not _HAS_FCNTL:  # pragma: no cover - non-POSIX
        raise QueueOwnershipError(
            "this platform provides no fcntl.flock; exclusive queue ownership "
            "is unsupported here (NEXUS targets POSIX/Linux)"
        )


def _lock_descriptor(fd: int, *, blocking: bool) -> None:
    """Take an exclusive OS lock on ``fd`` or raise :class:`OSError`.

    ``flock`` semantics are the important part: the lock belongs to the open
    file description, not to a path and not to a PID.  A crashed or killed
    owner's descriptor is closed by the kernel and the lock disappears with it.
    """
    _require_posix_locking()
    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    fcntl.flock(fd, flags)


def _unlock_descriptor(fd: int) -> None:
    """Release the OS lock held on ``fd`` (idempotent, never raises)."""
    if not _HAS_FCNTL:  # pragma: no cover - non-POSIX
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:  # pragma: no cover - already released/closed
        pass


#: A verifier re-measures a handler result against the filesystem. It must
#: be sync (the queue runs it in a worker thread) and side-effect free.
ArtifactVerifier = Callable[[dict[str, object], dict[str, object]], VerificationOutcome]


@dataclass(frozen=True)
class ArtifactPublication:
    """Queue-owned publication step for lanes with an external destination.

    Two-phase, recoverable publication (Gate 5 final repair):

    ``publish(payload, result)``
        atomically moves the verified staged artifact to its final name and
        returns the result patch (``artifact_path`` → published).  It must
        keep the *previous* published artifact recoverable (the built-in
        pdf lane hard-links it to a ``.prev`` sibling before the rename).
    ``retract(payload, result)``
        undoes this attempt after a refusal.  Called with the pre-publish
        result it removes only the staged temp; called with the
        post-publish result (``artifact_path`` already the published name —
        i.e. the re-probe refused) it restores the previous artifact from
        the backup, or removes the refused bytes when there was none.  It
        never touches an artifact it cannot prove to be this attempt's.
    ``finalize(payload, result)`` (optional)
        runs only after the durable ``COMPLETED`` commit was confirmed and
        drops the backup.  A failure here is logged, never fatal: the
        published bytes are already the verified ones and a stray backup is
        cleaned by the next publication.

    All three run in a worker thread and must be idempotent (recovery may
    re-run them).  The queue calls ``publish`` only for the *current*
    execution (ownership re-checked right before it) — see
    ``_publish_and_reprobe``.
    """

    publish: Callable[[dict[str, object], dict[str, object]], dict[str, object]]
    retract: Callable[[dict[str, object], dict[str, object]], None]
    finalize: Callable[[dict[str, object], dict[str, object]], None] | None = None
    # ``confirm(payload, result)`` (optional, async)
    #     runs AFTER the artifact was independently verified and published but
    #     BEFORE the durable ``COMPLETED`` commit, and is the ONLY point at
    #     which a durable side effect that must accompany the job's success
    #     (e.g. the artifact→revision binding) may be committed.  It is
    #     fail-closed: a raised exception fails the job (retryable) and the
    #     attempt is retracted — a job can never be COMPLETED without its
    #     confirmation, and a confirmation can never outlive a rejected
    #     attempt.  It must be idempotent (a retry re-runs it).
    confirm: Callable[[dict[str, object], dict[str, object]], Awaitable[None]] | None = None
    # ``retract_confirmation(payload, result)`` (optional, async)
    #     undoes a *committed* confirmation when the attempt is superseded before
    #     its terminal commit.  The confirm hook can commit a durable side effect
    #     and then lose the ``COMPLETED`` CAS to a takeover that landed inside
    #     the confirm window; the queue calls this to remove exactly the row this
    #     attempt wrote (scoped by the queue-minted identity in the context),
    #     never a successor's.  It must be idempotent and must never raise (the
    #     queue only logs a failure here: the row is already non-terminal and
    #     recoverable, and the confirmation's own owner scope is the authority).
    retract_confirmation: (
        Callable[[dict[str, object], dict[str, object]], Awaitable[None]] | None
    ) = None


def default_artifact_publications() -> dict[str, ArtifactPublication]:
    """Built-in publications keyed by job type (task-181).

    Only ``pdf_extract`` — the single lane whose artifact destination
    (``<stem>.extracted.txt`` sidecar) lives *outside* the job workspace.
    Workspace-scoped lanes (creative_render / slideshow_render / story) are
    published at delivery, after verification, by the completion notifier.
    """
    from nexus_ai_agent.jobs.feature_verification import (
        finalize_pdf_text_artifact,
        publish_pdf_text_artifact,
        retract_pdf_text_artifact,
    )

    return {
        "pdf_extract": ArtifactPublication(
            publish=publish_pdf_text_artifact,
            retract=retract_pdf_text_artifact,
            finalize=finalize_pdf_text_artifact,
        ),
    }


logger = logging.getLogger(__name__)

#: Queue-owned key under which the verification block is persisted inside
#: the result payload — the traceability link from Job Result back to the
#: verified artifact identities.
VERIFICATION_RESULT_KEY = "artifact_verification"

#: Cadence for the queue-owned liveness witness. Recovery has no default stale
#: window; callers that opt into expiry-gated takeover should choose a window
#: comfortably larger than this cadence (>= 30s gives six refresh opportunities).
#: The heartbeat is evidence only: it never grants or extends execution authority.
HEARTBEAT_INTERVAL_SECONDS = 5.0


class _AttemptTransitionError(RuntimeError):
    """A queue CAS succeeded but its matching attempt-ledger CAS did not."""


class _PromotionRefused(RuntimeError):
    """The staged→final promotion failed its post-promotion gate (internal).

    Raised by :meth:`InProcessJobQueue._promote_staged_artifacts` after it has
    rolled the destination back to the previous generation; the job is then
    failed closed — it can never reach ``COMPLETED`` on unverified bytes.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _file_identity(path: Path) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of the entry at ``path`` (no symlink follow), or ``None``.

    A rename keeps the inode, so the identity recorded for a quarantined file
    is the identity of the bytes that land at the final path.
    """
    try:
        status = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return (status.st_dev, status.st_ino)


def _fsync_file(path: Path) -> None:
    """Flush one file's already-written bytes to disk before it is renamed."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_directory(path: Path) -> None:
    """Persist a directory's entries (POSIX; a harmless no-op elsewhere)."""
    if not hasattr(os, "O_DIRECTORY"):  # pragma: no cover - non-POSIX platform
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class JobCompletion:
    """Terminal-state snapshot handed to the completion hook.

    ``payload`` is the original job payload, so hooks can route the
    notification (e.g. to the Telegram chat that enqueued the job).
    """

    job_id: str
    job_type: str
    status: JobStatus
    result: dict[str, object] | None
    error: str | None
    payload: dict[str, object]


@dataclass(frozen=True)
class _EnqueueOutcome:
    """What the durable insert actually did (idempotency made observable)."""

    job_id: str
    created: bool
    payload_conflict: bool
    payload_digest: str
    status: str
    status_known: bool
    rejected: bool = False


#: Namespace of the execution metadata the *queue* writes into a handler result
#: (job id, attempt, fence check, post-publish marker). A handler runs untrusted
#: code, so these keys are stripped before any verification reads the result —
#: otherwise a handler could impersonate queue context and, for example, tell the
#: verifier that a publication already happened.
QUEUE_METADATA_PREFIX = "_queue_"


def handler_result_view(result: Mapping[str, Any]) -> dict[str, Any]:
    """The handler's own claims: everything the queue did not write itself."""
    return {
        str(key): value
        for key, value in result.items()
        if not str(key).startswith(QUEUE_METADATA_PREFIX)
    }


def default_artifact_verifiers() -> dict[str, ArtifactVerifier]:
    """Built-in verifiers keyed by job type.

    Every job type in ``worker.default_job_handlers`` is verified by
    default (task-178 established the contract with ``creative_render``;
    task-180 closed the remaining GAPs):

    * ``creative_render`` — the canonical one-shot chain (/edit /caption
      /grade);
    * ``slideshow_render`` — the Wave 2.5 render lane (GAP-A);
    * ``story`` — the locally rendered PNG story image (GAP-C);
    * ``pdf_extract`` — the persisted extracted-text artifact (GAP-B);
    * ``creative.federation.golden_pipeline`` — the sealed NEF verdict, whose
      digests and inventory are re-validated structurally (the job publishes no
      file: the signed report *is* the artifact).

    A lying, stale, truncated or zero-byte artifact can never complete a
    job. The registry stays additive: ``tests/architecture/
    test_verification_registry_ratchet.py`` fails if a handler is ever
    registered without a verifier, so no job type can silently regress to
    the historical unverified semantics.
    """
    from nexus_ai_agent.creative.federation.worker_adapter import (
        federation_golden_pipeline_verifier,
    )
    from nexus_ai_agent.creative.storyboard_jobs import storyboard_render_verifier
    from nexus_ai_agent.jobs.creative_verification import (
        creative_render_verifier,
        slideshow_render_verifier,
    )
    from nexus_ai_agent.jobs.feature_verification import pdf_extract_verifier, story_verifier

    return {
        "creative_render": creative_render_verifier,
        "storyboard_render": storyboard_render_verifier,
        "slideshow_render": slideshow_render_verifier,
        "story": story_verifier,
        "pdf_extract": pdf_extract_verifier,
        "creative.federation.golden_pipeline": federation_golden_pipeline_verifier,
    }


class InProcessJobQueue:
    """Persist jobs in SQLite and execute them in the current process."""

    def __init__(
        self,
        db_path: Path | str,
        handlers: dict[str, JobHandler] | None = None,
        *,
        on_job_finished: JobCompletionHook | None = None,
        artifact_verifiers: Mapping[str, ArtifactVerifier] | None = None,
        artifact_publications: Mapping[str, ArtifactPublication] | None = None,
        causal_observer: CausalObserver | None = None,
        worker_id: str | None = None,
        lease_ttl_s: float = 30.0,
    ) -> None:
        self.db_path = Path(db_path)
        self._sqlite_path = str(db_path)
        self._artifact_root = Path(f"{self._sqlite_path}.artifacts")
        self._on_job_finished = on_job_finished
        self._lease_ttl_s = _validate_finite_positive(lease_ttl_s, name="lease_ttl_s")
        resolved_worker = worker_id if worker_id is not None else f"worker-{os.getpid()}-{id(self)}"
        if not isinstance(resolved_worker, str) or not resolved_worker.strip():
            raise ValueError("worker_id must be a non-empty string")
        self._worker_id = resolved_worker.strip()
        # task-231-provenance-ledger: optional observer for durable transitions
        # recorded AFTER commit into the causal journal (the Project Graph
        # ledger). It has no authority: it receives facts, never decisions,
        # and its failure is logged degradation — never a job outcome.
        self._causal_observer = causal_observer
        # ``artifact_verifiers=None`` installs the built-in registry
        # (creative_render verified by default); pass ``{}`` to opt out.
        self._artifact_verifiers: dict[str, ArtifactVerifier] = (
            dict(default_artifact_verifiers())
            if artifact_verifiers is None
            else dict(artifact_verifiers)
        )
        # ``artifact_publications=None`` installs the built-in registry
        # (pdf_extract staged publication); pass ``{}`` to opt out.
        self._artifact_publications: dict[str, ArtifactPublication] = (
            dict(default_artifact_publications())
            if artifact_publications is None
            else dict(artifact_publications)
        )
        if self._sqlite_path != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._handlers: dict[str, JobHandler] = dict(handlers or {})
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # Active task -> reserved attempt.  Shutdown snapshots these exact
        # fencing tokens before cancelling tasks, so it can never infer an
        # attempt from a job id and accidentally reset a peer's newer work.
        self._local_claims: dict[str, tuple[asyncio.Task[None], ExecutionClaim]] = {}
        # Owner task -> its bounded heartbeat child. The owner done-callback
        # cancels the child; shutdown also snapshots and awaits every child so
        # cancellation cannot leave an orphan refresh loop behind.
        self._heartbeat_tasks: dict[asyncio.Task[None], asyncio.Task[None]] = {}
        # Crash-injection point for tests/diagnostics ONLY: when set, it is
        # called exactly between the two promotion renames of a staged
        # artifact pair (after the MP4 lands, before the passport does).
        # Production code never sets it.
        self._between_promote_replaces_hook: Callable[[], None] | None = None
        # Serializes promotion/reconciliation per DESTINATION in this process
        # (a per-path re-entrant lock, so two jobs with different final paths
        # never block each other); the per-path file lock below serializes
        # across processes.  ``_promotion_lock`` guards only the dictionary.
        self._promotion_lock = threading.RLock()
        self._promotion_path_locks: dict[str, threading.RLock] = {}
        # Counts both owners and threads waiting to acquire each path lock.
        # Eviction is safe only when the count reaches zero under the parent lock.
        self._promotion_path_lock_refs: dict[str, int] = {}
        self._held_promotion_locks: dict[str, int] = {}
        self._db_lock = threading.Lock()
        self._tx_hook_local = threading.local()
        # In-flight artifact publications.  ``asyncio.to_thread`` hands the
        # work to a ThreadPoolExecutor thread; cancelling the awaiting task
        # does NOT interrupt that thread, so shutdown must explicitly *drain*
        # every registered future before it releases the exclusive process
        # lock.  Otherwise a successor could acquire ownership while this
        # process's old publication was still renaming files.
        self._publication_threads: set[asyncio.Future[dict[str, object]]] = set()
        # Set as soon as shutdown starts: no *new* publication may begin after
        # that point (already-running ones are drained, never abandoned).
        self._publishing_closed = False
        self._shutdown_lock: asyncio.Lock | None = None
        self._shutdown_complete = False
        self._memory_connection: sqlite3.Connection | None = None
        if self._sqlite_path == ":memory:":
            self._memory_connection = sqlite3.connect(":memory:", check_same_thread=False)
            self._memory_connection.row_factory = sqlite3.Row
        self._initialize_db()
        # Phase 3 (hardened): OS-managed exclusive ownership.  Acquired
        # explicitly via acquire_ownership() — never in __init__ or enqueue —
        # so tests that create several instances for CAS-fencing coverage are
        # not accidentally serialised.  The composition root must acquire the
        # lock *before* startup recovery; see docs/architecture/JOB_LIFECYCLE.md.
        self._lock_fd: int | None = None
        self._lock_file: Path | None = None

    def _lock_path(self) -> Path:
        """Path of the rendezvous file backing this queue's exclusive lock."""
        return self.db_path.parent / (self.db_path.name + _LOCK_FILE_SUFFIX)

    def _acquire_flock(self) -> int:
        """Acquire exclusive process ownership of this queue's sidecar.

        Implements the :class:`QueueOwnershipError` invariant with an
        operating-system-managed advisory lock::

            fd = open(<sidecar>.lock, O_CREAT | O_RDWR)   # stable rendezvous
            flock(fd, LOCK_EX | LOCK_NB)                  # held by this fd
            write PID into fd                             # diagnostics only

        Why this is crash-safe and race-free, and what the previous PID
        lock-file implementation got wrong:

        * **No stale-lock reclamation.**  The kernel owns the lock's lifetime.
          If the owner crashes, ``SIGKILL``-dies or is ``os._exit``-ed, its
          descriptors close and the lock vanishes.  There is no
          "is the PID alive? → unlink → retry" window, which is the window in
          which two processes could previously both delete a *live* lock file
          and both create their own — two owners, one sidecar.
        * **No PID-reuse hazard.**  A recycled PID cannot inherit or forge
          ownership, because ownership is a descriptor property, not a number.
        * **No crash between create and write.**  A lock file with no (or a
          truncated) PID is still a perfectly good rendezvous inode: the lock
          is decided by ``flock``, and the PID content is only a diagnostic
          hint.  The old code parsed that content and treated a parse failure
          as "stale", i.e. it *granted* ownership on the basis of unreadable
          evidence.
        * **The rendezvous file is never deleted.**  Unlinking a lock file on
          release is the classic way to manufacture two lockers on two
          different inodes: process A holds inode 1, A releases *and unlinks*,
          B creates inode 2 and locks it, while C (which opened the path
          before the unlink) locks the now-orphaned inode 1.  B and C both
          believe they are the owner.  Keeping one inode forever removes that
          class of bug; the file is a lock *anchor*, not a lease record.

        Raises :class:`QueueOwnershipError` if another live process holds the
        lock or the rendezvous file cannot be opened.
        """
        lock_path = self._lock_path()
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise QueueOwnershipError(f"queue lock directory unavailable: {exc}") from exc

        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        except OSError as exc:
            raise QueueOwnershipError(f"queue lock file unavailable: {exc}") from exc

        try:
            _lock_descriptor(fd, blocking=False)
        except OSError:
            # Another live process holds the lock.  Read its diagnostic PID
            # only to make the error message useful — never to decide.
            os.close(fd)
            raise QueueOwnershipError(
                f"queue already owned by another live process "
                f"(lock: {lock_path}, recorded pid hint: {self._read_owner_hint(lock_path)})"
            ) from None
        except QueueOwnershipError:
            os.close(fd)
            raise

        # Diagnostic annotation only.  A failure here must not drop a lock we
        # legitimately hold, so it is best-effort by construction.
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.fsync(fd)
        except OSError:  # pragma: no cover - exotic filesystems
            pass

        self._lock_file = lock_path
        return fd

    @staticmethod
    def _read_owner_hint(lock_path: Path) -> str:
        """Best-effort recorded-PID hint for diagnostics (never a decision)."""
        try:
            raw = lock_path.read_text().strip()
        except OSError:
            return "unreadable"
        return raw or "unwritten"

    def mark_unknown(self, claim: ExecutionClaim) -> None:
        """Record an UNKNOWN outcome for the current attempt.

        Phase 4 safe retry boundary: when an external operation's outcome
        is unknown (crash during execution, lost response), the handler
        must call this to signal that automatic retry is unsafe.  The
        job is not automatically retried until reconcile() is called
        with the previous outcome evidence.

        This prevents non-idempotent operations from being silently
        re-executed when the previous execution's outcome is unknown.
        """
        row = self._fetch_row(claim.job_id)
        if row is None:
            return
        self._record_unknown_marker(claim, str(row["job_type"]))

    def _record_unknown_marker(self, claim: ExecutionClaim, job_type: str) -> None:
        """Persist an UNKNOWN marker on the job row."""
        with self._connection() as conn:
            conn.execute(
                "UPDATE nexus_job_queue SET unknown_outcome = 'unknown' WHERE id = ?",
                (claim.job_id,),
            )

    def is_unknown(self, job_id: str) -> bool:
        """Check if a job has an UNKNOWN outcome marker.

        Returns True if the job row has unknown_outcome == 'unknown',
        meaning the previous attempt's outcome is unknown and
        automatic retry is unsafe until reconcile() is called.
        """
        with self._connection() as conn:
            row = conn.execute(
                "SELECT unknown_outcome FROM nexus_job_queue WHERE id = ?",
                (job_id,),
            ).fetchone()
            return row is not None and row["unknown_outcome"] == "unknown"

    # -- opt-in reliability seams (W1) ------------------------------------- #
    def reliability_seams(self) -> QueueReliabilitySeams:
        """The reliability stack that belongs to this queue's sidecar.

        Opt-in by construction: the sidecar (``<queue>.reliability.sqlite3``) is
        created on first use and no table the queue owns is touched, so a queue
        that never asks for a seam behaves exactly as it did before.
        """
        return seams_for_queue(self.db_path)

    def reliability_snapshot(self, job_id: str) -> dict[str, Any]:
        """Liveness and cancellation evidence for one job (read-only, JSON-able)."""
        with self.reliability_seams() as seams:
            return seams.snapshot(job_id)

    def request_fenced_cancellation(self, job_id: str) -> dict[str, Any]:
        """Apply the two-stage cancellation contract to the reliability state."""
        with self.reliability_seams() as seams:
            outcome = seams.request_cancellation(job_id)
        return {
            "job_id": outcome.job_id,
            "stage": outcome.stage,
            "status": outcome.status,
            "fencing_epoch": outcome.fencing_epoch,
            "receipt_id": None if outcome.receipt is None else outcome.receipt.receipt_id,
        }

    def reconcile(
        self, job_id: str, outcome: str, evidence: dict[str, object] | None = None
    ) -> bool:
        """Reconcile a previous UNKNOWN outcome before retry.

        Phase 4: the previous outcome must be reconciled before the next
        attempt starts.  The caller provides the actual outcome ("succeeded"
        or "failed") and optional evidence.  This updates the unknown_outcome
        column to record the reconciliation.

        Returns True if reconciliation succeeded.
        """
        marker = f"reconciled:{outcome}"
        if evidence:
            marker += f":{json.dumps(evidence)}"
        with self._connection() as conn:
            conn.execute(
                "UPDATE nexus_job_queue SET unknown_outcome = ? WHERE id = ?",
                (marker, job_id),
            )
        return True

    async def acquire_ownership(self) -> None:
        """Acquire exclusive queue ownership before any recovery or execution.

        Phase 3 (hardened): the application calls this when starting the queue
        to ensure exactly one live process owns the sidecar.  Raises
        :class:`QueueOwnershipError` if another live process holds the lock —
        callers must treat that as fatal and **not** proceed to
        ``resume_pending`` (recovery under uncertain ownership is how two
        processes recover and execute the same row).

        Idempotent for the owning process: a second call is a no-op while the
        lock is held.  Safe to call after a failed attempt.

        Tests that create multiple queue instances for fencing tests should
        NOT call this method — they test multi-process coexistence via CAS
        fencing, not exclusive ownership.
        """
        if self._sqlite_path == ":memory:":
            return
        if self._lock_fd is None:
            self._lock_fd = await asyncio.to_thread(self._acquire_flock)

    @property
    def owns_process_lock(self) -> bool:
        """Whether this instance currently holds the exclusive process lock."""
        return self._lock_fd is not None

    def assert_single_owner(self) -> None:
        """Fail closed if a file-backed queue does not hold its exclusive OS lock."""
        if self._sqlite_path != ":memory:" and self._lock_fd is None:
            raise QueueOwnershipError(
                f"queue does not hold exclusive single-owner lock for {self._sqlite_path}"
            )

    def _release_flock(self) -> None:
        """Release the exclusive process lock (idempotent, safe to double-call).

        Releases the OS lock and closes the descriptor.  The rendezvous file
        itself is deliberately preserved (see :meth:`_acquire_flock`): deleting
        it would let a later opener lock a *different* inode while a
        concurrent opener still holds the old one.

        Every unexpected failure is swallowed: releasing ownership must never
        turn a clean shutdown into a crash, and a descriptor we fail to unlock
        is still released by the kernel when the process exits.
        """
        fd, lock_path = self._lock_fd, self._lock_file
        # Clear the state first so a re-entrant call cannot act on a descriptor
        # that is already being closed.
        self._lock_fd = None
        self._lock_file = None
        if fd is None:
            return
        _unlock_descriptor(fd)
        try:
            os.close(fd)
        except OSError:  # pragma: no cover - already closed
            pass
        if lock_path is not None:  # pragma: no cover - diagnostics only
            logger.debug("queue_ownership_released lock_file=%s", lock_path)

    def register_handler(self, job_type: str, handler: JobHandler) -> None:
        """Register the explicit application handler for ``job_type``."""
        normalized = job_type.strip()
        if not normalized:
            raise ValueError("job_type must not be empty")
        self._handlers[normalized] = handler

    def register_artifact_verifier(self, job_type: str, verifier: ArtifactVerifier) -> None:
        """Register (or replace) the artifact verifier for ``job_type``."""
        normalized = job_type.strip()
        if not normalized:
            raise ValueError("job_type must not be empty")
        self._artifact_verifiers[normalized] = verifier

    def has_artifact_verifier(self, job_type: str) -> bool:
        """Whether this queue can independently verify ``job_type`` results.

        Public policy query for provider-neutral adapters. The queue retains
        ownership of the verifier registry; callers need not inspect its
        private mapping, and a missing verifier is never inferred from a
        handler's success result.
        """
        return self._artifact_verifiers.get(job_type) is not None

    def register_artifact_publication(
        self, job_type: str, publication: ArtifactPublication
    ) -> None:
        """Register (or replace) the publication step for ``job_type``."""
        normalized = job_type.strip()
        if not normalized:
            raise ValueError("job_type must not be empty")
        self._artifact_publications[normalized] = publication

    # ------------------------------------------------------------------
    # Causal recording (task-231-provenance-ledger). Each call follows its
    # durable queue commit and is strictly fail-safe: the ledger is
    # evidence, never authority — a broken ledger is logged degradation and
    # can never change a job outcome.
    # ------------------------------------------------------------------
    async def _record(self, event: CausalEvent) -> None:
        observer = self._causal_observer
        if observer is None:
            return
        try:
            await asyncio.to_thread(observer.observe, event)
        except Exception:  # noqa: BLE001 - the ledger must never break a job
            logger.warning(
                "causal_ledger_observe_failed job_id=%s kind=%s "
                "(ledger degraded; the durable job state remains authoritative)",
                event.job_id,
                event.kind.value,
                exc_info=True,
            )

    def _content_digest(self, raw_json: str | None) -> str | None:
        """Canonical content digest of a persisted JSON column (never raw bytes)."""
        if raw_json is None:
            return None
        try:
            return digest_of(json.loads(raw_json))
        except (TypeError, ValueError):
            return sha256_hex(raw_json.encode("utf-8"))

    @staticmethod
    def _artifact_facts(result: Mapping[str, object]) -> dict[str, object]:
        """The artifact identity the verified result claims (digest evidence)."""
        facts: dict[str, object] = {}
        for key in ("artifact_path", "output_path"):
            value = result.get(key)
            if isinstance(value, str) and value:
                facts["artifact_path"] = value
                break
        for key in ("sha256", "content_sha256"):
            value = result.get(key)
            if isinstance(value, str) and value:
                facts["artifact_sha256"] = value
                break
        size = result.get("size_bytes")
        if isinstance(size, int):
            facts["artifact_size_bytes"] = size
        return facts

    async def get_job_facts_async(self, job_id: str) -> JobFacts | None:
        """Async wrapper for :meth:`get_job_facts` (thread off the loop)."""
        return await asyncio.to_thread(self.get_job_facts, job_id)

    def get_job_facts(self, job_id: str) -> JobFacts | None:
        """The authoritative row as typed facts (the passport's read port).

        This is the one sanctioned way for the provenance plane to read
        execution truth: the row — not the ledger — is the source of truth
        for status, attempt, payload and result. ``status`` is the canonical
        parsed spelling (legacy ``failed`` reads ``failed_terminal``).
        """
        with self._db_lock, self._connection() as connection:
            row = connection.execute(
                """
                SELECT id, job_type, idempotency_key, payload_json, status, result_json,
                       error, attempt, created_at, started_at, finished_at, request_id,
                       request_fingerprint, transaction_id, artifact_passport_json,
                       attempt_history_json
                FROM nexus_job_queue WHERE id = ?
                """,
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        payload_raw = str(row["payload_json"])
        try:
            payload_obj = json.loads(payload_raw)
            payload = (
                {str(k): v for k, v in payload_obj.items()} if isinstance(payload_obj, dict) else {}
            )
        except ValueError:
            payload = {}
        result_raw = row["result_json"]
        result: dict[str, object] | None = None
        verification: dict[str, object] | None = None
        if result_raw is not None:
            try:
                parsed_result = json.loads(str(result_raw))
            except ValueError:
                parsed_result = None
            if isinstance(parsed_result, dict):
                result = {str(k): v for k, v in parsed_result.items()}
        if result is not None:
            block = result.get(VERIFICATION_RESULT_KEY)
            if isinstance(block, dict):
                verification = dict(block)

        attempt_history: list[dict[str, object]] = []
        attempt_history_known = True
        raw_history = row["attempt_history_json"]
        if raw_history is None:
            attempt_history_known = False
        else:
            try:
                parsed_history = json.loads(str(raw_history))
            except (TypeError, ValueError):
                attempt_history_known = False
            else:
                if isinstance(parsed_history, list) and all(
                    isinstance(item, dict) for item in parsed_history
                ):
                    attempt_history = [
                        {str(key): value for key, value in item.items()} for item in parsed_history
                    ]
                else:
                    attempt_history_known = False

        artifact_passport: dict[str, object] | None = None
        artifact_passport_known = True
        passport_raw = row["artifact_passport_json"]
        if passport_raw is not None:
            try:
                parsed_passport = json.loads(str(passport_raw))
            except (TypeError, ValueError):
                artifact_passport_known = False
            else:
                if isinstance(parsed_passport, dict):
                    artifact_passport = {str(key): value for key, value in parsed_passport.items()}
                else:
                    artifact_passport_known = False

        # An unknown persisted spelling is an expected corrupt-row case
        # (``parse_job_status`` raises ValueError for it, fail-closed): the
        # raw spelling is surfaced with ``status_known=False`` so the
        # provenance plane can degrade explicitly instead of crashing —
        # never a guessed canonical status.
        try:
            status = parse_job_status(str(row["status"])).value
            status_known = True
        except ValueError:
            status = str(row["status"])
            status_known = False
        return JobFacts(
            job_id=str(row["id"]),
            job_type=str(row["job_type"]),
            idempotency_key=str(row["idempotency_key"] or ""),
            status=status,
            attempt=int(row["attempt"] or 0),
            error=str(row["error"]) if row["error"] is not None else None,
            created_at=str(row["created_at"]) if row["created_at"] is not None else None,
            started_at=str(row["started_at"]) if row["started_at"] is not None else None,
            finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
            payload=payload,
            payload_digest=self._content_digest(payload_raw),
            result=result,
            result_digest=self._content_digest(str(result_raw) if result_raw is not None else None),
            verification=verification,
            status_known=status_known,
            request_id=str(row["request_id"]) if row["request_id"] is not None else None,
            request_fingerprint=(
                str(row["request_fingerprint"]) if row["request_fingerprint"] is not None else None
            ),
            transaction_id=(
                str(row["transaction_id"]) if row["transaction_id"] is not None else None
            ),
            attempt_history=attempt_history,
            attempt_history_known=attempt_history_known,
            artifact_passport=artifact_passport,
            artifact_passport_known=artifact_passport_known,
        )

    async def enqueue(
        self,
        *,
        job_type: str,
        idempotency_key: str,
        payload: dict[str, object],
    ) -> str:
        """Persist one request snapshot, observe the commit, then schedule it.

        Exact duplicate delivery reuses the existing row. Changed creative
        requests under the same idempotency key are observed and rejected;
        other legacy job types retain first-payload-wins behavior, with the
        conflict recorded. The observer sees only post-commit facts and cannot
        change queue authority.
        """
        normalized = job_type.strip()
        if not normalized:
            raise ValueError("job_type must not be empty")
        if not idempotency_key.strip():
            raise ValueError("idempotency_key must not be empty")

        # Freeze the caller-owned mapping before yielding to the worker thread.
        # The exact canonical JSON snapshot below drives persistence, request
        # identity, and the post-commit observer digest even if the caller
        # mutates its original dictionary while the insert is in flight.
        try:
            payload_json = canonical_json(payload)
            parsed_payload = json.loads(payload_json)
        except (TypeError, ValueError) as exc:
            raise CreativePassportError("queue payload must be canonical JSON") from exc
        if not isinstance(parsed_payload, dict):
            raise CreativePassportError("queue payload must serialize to a JSON object")
        payload_snapshot = {str(key): value for key, value in parsed_payload.items()}

        outcome = await asyncio.to_thread(
            self._insert_or_get,
            normalized,
            idempotency_key,
            payload_snapshot,
            payload_json,
        )
        if outcome.created:
            await self._record(
                CausalEvent(
                    kind=EventKind.JOB_ENQUEUED,
                    job_id=outcome.job_id,
                    job_type=normalized,
                    idempotency_key=idempotency_key,
                    status=outcome.status,
                    payload_digest=outcome.payload_digest,
                    occurred_at=_now(),
                )
            )
        else:
            resolution = (
                "creative_request_rejected"
                if outcome.rejected
                else "first_dispatch_wins"
                if outcome.payload_conflict
                else "existing_request_reused"
            )
            await self._record(
                CausalEvent(
                    kind=EventKind.JOB_ENQUEUE_DUPLICATE,
                    job_id=outcome.job_id,
                    job_type=normalized,
                    idempotency_key=idempotency_key,
                    status=outcome.status,
                    payload_digest=outcome.payload_digest,
                    detail={
                        "payload_conflict": outcome.payload_conflict,
                        "resolution": resolution,
                        "status_known": outcome.status_known,
                    },
                    occurred_at=_now(),
                )
            )
        if outcome.rejected:
            raise CreativeRequestConflictError(
                "creative idempotency key is already bound to a different request"
            )
        self._schedule(outcome.job_id)
        return outcome.job_id

    async def get_status(self, job_id: str) -> JobStatus:
        row = await asyncio.to_thread(self._fetch_row, job_id)
        if row is None:
            raise KeyError(f"unknown job: {job_id}")
        try:
            return parse_job_status(str(row["status"]))
        except ValueError as exc:
            raise RuntimeError(f"invalid persisted job status for {job_id}") from exc

    async def get_result(self, job_id: str) -> dict[str, object] | None:
        row = await asyncio.to_thread(self._fetch_row, job_id)
        if row is None:
            raise KeyError(f"unknown job: {job_id}")
        result_json = row["result_json"]
        if result_json is None:
            return None
        result = json.loads(str(result_json))
        if not isinstance(result, dict):
            raise RuntimeError(f"invalid persisted result for {job_id}")
        return {str(key): value for key, value in result.items()}

    async def get_request_identity(self, job_id: str) -> dict[str, object]:
        """Return the durable request and transaction IDs for one queue row."""
        row = await asyncio.to_thread(self._fetch_row_full, job_id)
        if row is None:
            raise KeyError(f"unknown job: {job_id}")
        identity_fields = ("request_id", "request_fingerprint", "transaction_id")
        if any(row[field] is None for field in identity_fields):
            raise RuntimeError(f"request identity is incomplete for job {job_id}")
        return {
            "job_id": job_id,
            "job_type": str(row["job_type"]),
            "idempotency_key": str(row["idempotency_key"]),
            "request_id": str(row["request_id"]),
            "request_fingerprint": str(row["request_fingerprint"]),
            "transaction_id": str(row["transaction_id"]),
        }

    async def get_attempt_history(self, job_id: str) -> list[dict[str, object]]:
        """Read durable execution-attempt records, oldest first."""
        history = await asyncio.to_thread(self._fetch_attempt_history, job_id)
        if history is None:
            raise KeyError(f"unknown job: {job_id}")
        return history

    async def get_artifact_passport(self, job_id: str) -> dict[str, object]:
        """Re-measure and return the persisted ``timeline.trim`` evidence passport."""
        context = await asyncio.to_thread(self._fetch_passport_context, job_id)
        if context is None:
            raise KeyError(f"unknown job: {job_id}")
        queue_record, attempt_record, stored_passport = context
        verifier = self._artifact_verifiers.get(CREATIVE_RENDER_JOB_TYPE)
        if verifier is None:
            raise CreativePassportError("creative passport re-read requires its artifact verifier")
        result: dict[str, object] | None = None
        if queue_record["result_json"] is not None:
            parsed_result = json.loads(str(queue_record["result_json"]))
            if not isinstance(parsed_result, dict):
                raise CreativePassportError("queue result attached to passport is malformed")
            result = {str(key): value for key, value in parsed_result.items()}
        passport = await asyncio.to_thread(
            reverify_stored_passport,
            artifact_root=self._artifact_root,
            job_record=queue_record,
            attempt_record=attempt_record,
            stored_passport_json=stored_passport,
            verifier=verifier,
        )
        if result is not None and result.get("artifact_passport_id") != passport.passport_id:
            raise CreativePassportError("queue result names a different artifact passport")
        if result is None and str(queue_record["status"]) == JobStatus.COMPLETED.value:
            raise CreativePassportError("completed queue result is missing its passport reference")
        return passport.model_dump(mode="json")

    async def get_result_chain(self, job_id: str) -> dict[str, object]:
        """The Result end of the canonical chain for one job.

        Assembles a ``jobs.lifecycle.JobResult`` from durable facts only:
        the row (status, attempt, error) plus the persisted payload and the
        queue-owned ``artifact_verification`` block. Raises ``KeyError``
        for unknown jobs, like ``get_status``.
        """
        from nexus_ai_agent.jobs.lifecycle import JobResult

        row = await asyncio.to_thread(self._fetch_row_full, job_id)
        if row is None:
            raise KeyError(f"unknown job: {job_id}")
        payload = json.loads(str(row["payload_json"]))
        result_json = row["result_json"]
        result = json.loads(str(result_json)) if result_json is not None else None
        verification = None
        if isinstance(result, dict) and isinstance(result.get(VERIFICATION_RESULT_KEY), dict):
            verification = dict(result[VERIFICATION_RESULT_KEY])
        job_result = JobResult.from_parts(
            job_id=job_id,
            payload=payload,
            result=result,
            attempt=int(row["attempt"] or 0),
            execution_status=parse_job_status(str(row["status"])).value,
            verification=verification,
            error=str(row["error"]) if row["error"] is not None else None,
        )
        chain = job_result.to_dict()
        chain["request_identity"] = {
            field: (str(row[field]) if row[field] is not None else None)
            for field in ("request_id", "request_fingerprint", "transaction_id")
        }
        return chain

    async def resume_pending(self, *, stale_after: timedelta | None = None) -> list[str]:
        """Requeue jobs left unfinished by a previous process (explicit takeover).

        This is the **only** way ownership of an in-flight row changes hands:
        ``processing``/``verifying`` rows are reset to ``pending`` (attempt
        untouched) and re-scheduled; the next reservation mints a strictly
        higher fencing token, so whatever the previous owner still does is
        rejected by every fenced CAS.

        ``stale_after=None`` (process-startup recovery — the bot's
        ``post_init``/webhook startup) relies on the composition roots'
        exclusive queue-owning process per sidecar: the previous owner is dead
        by construction, so a row with a valid queue-owned heartbeat may be
        reclaimed regardless of heartbeat age. Legacy in-flight rows whose
        heartbeat is UNKNOWN are still refused: startup is not permission to
        invent liveness or resurrect an unprovable attempt. With
        ``stale_after`` set, only in-flight rows whose valid heartbeat is
        strictly older than the window are taken over; fresh, equal-boundary
        and UNKNOWN heartbeats are refused (ambiguity fails closed).
        ``pending`` rows are always re-scheduled. Rows this very process is
        executing are never taken over. Terminal rows are never touched.
        """
        # Startup reconciliation runs FIRST, before any pending or in-flight row
        # is claimed and before any recovered execution is scheduled: interrupted
        # promotion backups and completed-job approval reservations are settled
        # while no worker can yet be running. Nothing awaits after the scheduling
        # loop below, so the scheduled tasks stay registered in ``self._tasks``
        # until the caller observes them.
        reconciled = await asyncio.to_thread(self._reconcile_completed_approval_reservations)
        if reconciled:
            logger.info("approval_reservations_reconciled count=%d", reconciled)
        swept = await asyncio.to_thread(self._reconcile_storyboard_promotion_backups)
        if swept:
            logger.debug("storyboard_promotion_backups_swept count=%d", swept)
        live = {job_id for job_id, task in self._tasks.items() if not task.done()}
        reset = await asyncio.to_thread(self._reset_unfinished, stale_after, live)
        for job_id, job_type, attempt in reset:
            if attempt is not None:
                # A real ownership transfer: the row was IN FLIGHT with a
                # minted fencing token that recovery superseded. A row that
                # merely sat in ``pending`` was never owned — re-listing it
                # is scheduling, not a takeover, and is not journaled.
                # Recorded BEFORE scheduling the successor execution: the
                # causal order (takeover → fresh reservation) must be the
                # journal order, not a race.
                await self._record(
                    CausalEvent(
                        kind=EventKind.JOB_TAKEOVER,
                        job_id=job_id,
                        job_type=job_type,
                        attempt=attempt,
                        status=JobStatus.PENDING.value,
                        detail={
                            "mode": "expiry_gated" if stale_after is not None else "startup",
                            "fencing": "previous token superseded by the next reservation",
                        },
                        occurred_at=_now(),
                    )
                )
            self._schedule(job_id)
        return [job_id for job_id, _, _ in reset]

    async def resume_pending_jobs(self) -> list[str]:
        """Requeue jobs currently sitting in ``pending`` and run them here.

        Operator/CLI entry point (D1: ``nexus jobs resume``). Unlike
        :meth:`resume_pending` — process-startup recovery, which also claims
        orphaned ``processing``/``verifying`` rows — this never touches
        in-flight rows: a live owner process (usually the bot) may still be
        executing those, and re-running them here would duplicate side
        effects.
        """
        job_ids = await asyncio.to_thread(self._select_pending)
        for job_id in job_ids:
            self._schedule(job_id)
        return job_ids

    async def recover_job(self, job_id: str, *, stale_after: timedelta | None = None) -> list[str]:
        """Recover one orphaned job with expiry-gated takeover.

        UNKNOWN outcomes are not retried until reconciled. Unlike
        :meth:`resume_pending` (whole-sidecar startup recovery), this primitive
        can touch only ``job_id``. With ``stale_after=None`` it observes only;
        otherwise takeover requires a valid queue-owned heartbeat strictly
        older than the cutoff. Fresh, boundary, missing, malformed and future
        heartbeats are refused; ``started_at`` is never a liveness proof.
        Terminal rows are never touched.
        """
        if await asyncio.to_thread(self.is_unknown, job_id):
            logger.warning(
                "job_recovery_skipped_unknown job_id=%s "
                "reason=unknown_outcome_requires_reconciliation",
                job_id,
            )
            return []
        if stale_after is None:
            return []  # observe-only: a runtime reconcile must opt in explicitly
        live = {jid for jid, task in self._tasks.items() if not task.done()}
        reset = await asyncio.to_thread(self._reset_unfinished, stale_after, live, {job_id})
        for jid, job_type, attempt in reset:
            if attempt is not None:
                await self._record(
                    CausalEvent(
                        kind=EventKind.JOB_TAKEOVER,
                        job_id=jid,
                        job_type=job_type,
                        attempt=attempt,
                        status=JobStatus.PENDING.value,
                        detail={
                            "mode": "job_scoped",
                            "fencing": "previous token superseded by the next reservation",
                        },
                        occurred_at=_now(),
                    )
                )
            self._schedule(jid)
        return [jid for jid, _, _ in reset]

    async def cancel(self, job_id: str, *, expected_attempt: int) -> bool:
        """Request cancellation of an in-flight job (fenced, additive primitive).

        Cancellation is a **process-lifecycle** event, never a business
        failure: an in-flight row (``processing``/``verifying``) is reset to
        ``pending`` under its *current* fencing token, so the row stays
        recoverable and the cancelled attempt's later completion is rejected by
        every fenced CAS.  This is the public, per-job form of the edge
        ``(PROCESSING/VERIFYING, PENDING)`` documented in
        ``jobs.lifecycle.TRANSITIONS`` (owner: *"queue (cancellation /
        shutdown)"*) and the ``JOB_REOPENED`` event kind.

        ``expected_attempt`` **binds** the cancellation to one specific
        execution and is mandatory: a caller that holds an attempt-scoped
        identity passes its fencing token, and the reset commits **only if the
        row is still that attempt**.  A stale identity (an older token) is
        therefore rejected and can never cancel a newer attempt; a bare
        ``job_id`` is never sufficient authority to cancel anything (fail
        closed — there is deliberately no job-level fallback).

        Returns ``True`` iff an in-flight attempt was affected.  A terminal row
        is never reopened, and a row that was never owned (``pending``) is not
        an in-flight attempt, so both return ``False``.  The reset CAS is fenced
        on ``attempt``: if a takeover or a competing reservation changed the row
        between the read and the write, the write commits nothing and this
        returns ``False`` (the caller must not announce anything).
        """
        row = await asyncio.to_thread(self._fetch_row, job_id)
        if row is None:
            return False
        try:
            status = parse_job_status(str(row["status"]))
        except ValueError:
            return False  # unknown durable spelling: never touch it (fail-closed)
        if status not in {JobStatus.PROCESSING, JobStatus.VERIFYING}:
            return False  # terminal rows are never reopened; pending was never owned
        raw_attempt = row["attempt"]
        if not isinstance(raw_attempt, int) or isinstance(raw_attempt, bool) or raw_attempt < 1:
            return False  # an in-flight row always carries a minted token
        attempt = raw_attempt
        if isinstance(expected_attempt, bool) or expected_attempt < 1:
            return False
        if attempt != expected_attempt:
            # A stale identity (or a lost race): the current owner is a newer
            # attempt.  Never mutate a newer execution on behalf of an older one.
            return False
        claim = ExecutionClaim(job_id=job_id, attempt=attempt)
        reset = await asyncio.to_thread(self._mark_pending, claim)
        if not reset:
            return False  # lost the fence: a newer owner (or terminal row) won
        # Stop the local execution if this process owns it.  The fenced reset
        # above already guarantees its later completion cannot commit, so this
        # is only about not leaving a doomed task running.
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
        await self._record(
            CausalEvent(
                kind=EventKind.JOB_REOPENED,
                job_id=job_id,
                job_type=str(row["job_type"]),
                attempt=claim.attempt,
                status=JobStatus.PENDING.value,
                detail={"mode": "cancel"},
                occurred_at=_now(),
            )
        )
        return True

    async def shutdown(self) -> None:
        """Stop execution, reopen owned attempts, then release the lock.

        Ordering is the contract, not an implementation detail:

        1. close publication (no *new* publish may begin),
        2. cancel and await every local worker task,
        3. cancel and await every heartbeat child,
        4. **drain in-flight publication threads** — cancelling a task that
           awaits ``run_in_executor`` does not stop the thread, so an
           un-drained publication could rename files after the lock was
           released and a successor owned the queue,
        5. reopen this queue's reserved attempts under their own fencing
           tokens (never a job-id-only sweep),
        6. release the exclusive process lock.

        Idempotent: repeated or concurrent calls run the body once.  A second
        call is a no-op rather than a second reopen/release pass.
        """
        if self._shutdown_lock is None:
            self._shutdown_lock = asyncio.Lock()
        async with self._shutdown_lock:
            if self._shutdown_complete:
                return
            await self._shutdown_once()
            self._shutdown_complete = True

    async def _shutdown_once(self) -> None:
        """Single-shot body of :meth:`shutdown`; see its ordering contract."""
        self._publishing_closed = True
        tasks = list(self._tasks.values())
        task_set = set(tasks)
        local_claims = {
            job_id: claim
            for job_id, (owner, claim) in self._local_claims.items()
            if owner in task_set
        }
        heartbeats = list(self._heartbeat_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for heartbeat in heartbeats:
            heartbeat.cancel()
        if heartbeats:
            await asyncio.gather(*heartbeats, return_exceptions=True)
        # Workers are gone, but their executor threads are not: drain them
        # before the row reopen below, so a drained publication cannot land
        # after this attempt has been marked pending.
        await self._drain_publications()
        for job_id, claim in local_claims.items():
            if not await asyncio.to_thread(self._mark_pending, claim):
                continue  # already settled, terminal, or superseded by a peer
            row = await asyncio.to_thread(self._fetch_row, job_id)
            await self._record(
                CausalEvent(
                    kind=EventKind.JOB_REOPENED,
                    job_id=job_id,
                    job_type=str(row["job_type"]) if row is not None else "",
                    attempt=claim.attempt,
                    status=JobStatus.PENDING.value,
                    detail={"mode": "shutdown"},
                    occurred_at=_now(),
                )
            )
        # Phase 3: release the process lock only *after* the workers, their
        # heartbeat children, and every in-flight publication thread above have
        # stopped.  Releasing earlier would let a second process acquire
        # ownership and start recovery while this one still had side effects
        # in flight.
        self._release_flock()

    def _schedule(self, job_id: str) -> None:
        existing = self._tasks.get(job_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(self._process_job(job_id))
        self._tasks[job_id] = task

        def forget_task(completed: asyncio.Task[None]) -> None:
            if self._tasks.get(job_id) is completed:
                self._tasks.pop(job_id, None)
            local = self._local_claims.get(job_id)
            if local is not None and local[0] is completed:
                self._local_claims.pop(job_id, None)
            heartbeat = self._heartbeat_tasks.get(completed)
            if heartbeat is not None:
                heartbeat.cancel()

        task.add_done_callback(forget_task)

    def _start_heartbeat(self, owner: asyncio.Task[None], claim: ExecutionClaim) -> None:
        """Attach one attempt-scoped liveness witness to a reserved owner."""
        heartbeat = asyncio.create_task(self._heartbeat_loop(owner, claim))
        self._heartbeat_tasks[owner] = heartbeat

        def forget_heartbeat(completed: asyncio.Task[None]) -> None:
            if self._heartbeat_tasks.get(owner) is completed:
                self._heartbeat_tasks.pop(owner, None)

        heartbeat.add_done_callback(forget_heartbeat)

    async def _wait_for_heartbeat(self) -> None:
        """Bounded production cadence; tests may gate this private seam."""
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    async def _heartbeat_loop(self, owner: asyncio.Task[None], claim: ExecutionClaim) -> None:
        """Refresh only while this exact owner/attempt is in flight.

        A lost fence or unreadable/invalid heartbeat stops the witness. A DB
        error is logged degradation: never synthesize a timestamp, never retry
        the job, and never turn the witness into execution authority. The
        in-flight UPDATE is shielded so cancellation cannot abandon a CAS that
        already began in its worker thread.
        """
        while not owner.done():
            await self._wait_for_heartbeat()
            if owner.done():
                return
            update = asyncio.create_task(asyncio.to_thread(self._refresh_heartbeat, claim))
            try:
                refreshed = await asyncio.shield(update)
            except asyncio.CancelledError:
                try:
                    await asyncio.shield(update)
                except Exception:  # noqa: BLE001 - witness failure is degradation
                    logger.warning(
                        "job_heartbeat_refresh_failed_during_cancellation job_id=%s attempt=%s",
                        claim.job_id,
                        claim.attempt,
                        exc_info=True,
                    )
                raise
            except Exception:  # noqa: BLE001 - never fabricate liveness evidence
                logger.warning(
                    "job_heartbeat_refresh_failed job_id=%s attempt=%s",
                    claim.job_id,
                    claim.attempt,
                    exc_info=True,
                )
                return
            if not refreshed:
                logger.info(
                    "job_heartbeat_stopped job_id=%s attempt=%s (fence or evidence lost)",
                    claim.job_id,
                    claim.attempt,
                )
                return

    def _refresh_heartbeat(self, claim: ExecutionClaim) -> bool:
        """Attempt-scoped CAS for activity evidence, not a new operation."""
        now = _utc_now()
        now_iso = now.isoformat()
        now_epoch_s = now.timestamp()
        with self._db_lock, self._write_connection() as connection:
            row = connection.execute(
                """
                SELECT heartbeat_at FROM nexus_job_queue
                WHERE id = ? AND status IN (?, ?) AND attempt = ?
                """,
                (
                    claim.job_id,
                    JobStatus.PROCESSING.value,
                    JobStatus.VERIFYING.value,
                    claim.attempt,
                ),
            ).fetchone()
            if row is None:
                return False
            previous = _parse_heartbeat(row["heartbeat_at"], now)
            if previous is None:
                return False
            cursor = connection.execute(
                """
                UPDATE nexus_job_queue SET heartbeat_at = ?
                WHERE id = ? AND status IN (?, ?) AND attempt = ? AND heartbeat_at = ?
                """,
                (
                    now_iso,
                    claim.job_id,
                    JobStatus.PROCESSING.value,
                    JobStatus.VERIFYING.value,
                    claim.attempt,
                    row["heartbeat_at"],
                ),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                """
                UPDATE nexus_attempt_leases
                SET heartbeat_at_s = ?, updated_at = ?
                WHERE job_id = ? AND attempt_epoch = ? AND status IN ('RUNNING', 'VERIFYING')
                """,
                (now_epoch_s, now_iso, claim.job_id, claim.attempt),
            )
            return True

    @staticmethod
    def _is_typed_render_preflight_error(exc: BaseException) -> bool:
        """Recognize typed failures that the real handler must persist and translate."""
        try:
            from nexus_ai_agent.creative.render_jobs import CreativeRenderError
        except ImportError:
            return False

        current: BaseException | None = exc
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            if isinstance(current, CreativeRenderError):
                return True
            seen.add(id(current))
            current = current.__cause__ or current.__context__
        return False

    async def _process_job(self, job_id: str) -> None:
        row = await asyncio.to_thread(self._fetch_row, job_id)
        if row is None:
            return
        try:
            if parse_job_status(str(row["status"])) in {
                JobStatus.COMPLETED,
                JobStatus.FAILED_RETRYABLE,
                JobStatus.FAILED_TERMINAL,
            }:
                return
        except ValueError:
            return  # unknown durable spelling: never execute it (fail-closed)

        # Trace (task-181): bind the durable job id for everything that runs
        # under this job — the handler's structlog events (worker) and the
        # queue's own lifecycle lines all carry it.  Task-local (each
        # _process_job runs as its own asyncio task), so concurrent jobs can
        # never cross-bind.
        structlog.contextvars.bind_contextvars(job_id=job_id)
        job_type = str(row["job_type"])
        payload_digest = self._content_digest(str(row["payload_json"]))

        # Claim-time structural failure: PENDING → FAILED_* before any
        # reservation is useful (no side effect has occurred).  "No handler"
        # is a deploy-level defect: the identical job cannot succeed until
        # the code changes ⇒ TERMINAL.  Unowned CAS (PENDING only): if
        # another process reserved the row meanwhile, nothing is announced.
        handler = self._handlers.get(job_type)
        if handler is None:
            error = f"no handler registered for job type {row['job_type']}"
            status = failure_status(FailureClass.TERMINAL)
            if not await asyncio.to_thread(self._fail_unclaimed, job_id, error, status):
                self._log_rejected(job_id, None, status)
                return
            await self._record(
                CausalEvent(
                    kind=EventKind.JOB_FAILED,
                    job_id=job_id,
                    job_type=job_type,
                    idempotency_key=str(row["idempotency_key"] or ""),
                    status=status.value,
                    error=error,
                    payload_digest=payload_digest,
                    detail={"phase": "claim_time_structural"},
                    occurred_at=_now(),
                )
            )
            logger.info(
                "job_failed job_id=%s type=%s status=%s error=%r",
                job_id,
                job_type,
                status.value,
                error,
            )
            await self._notify_completion(
                JobCompletion(
                    job_id=job_id,
                    job_type=job_type,
                    status=status,
                    result=None,
                    error=error,
                    payload={},
                )
            )
            return

        # Reservation: the RUNNING boundary and the ownership boundary.  A
        # PENDING-only CAS mints this execution's fencing token; a row that
        # is already PROCESSING/VERIFYING belongs to someone else (another
        # process over the same sidecar, or a live task) and is NOT ours.
        reservation = asyncio.create_task(asyncio.to_thread(self._mark_processing, job_id))
        try:
            # Shield the thread-backed CAS: cancelling this coroutine cannot
            # stop the worker thread after it has begun committing the claim.
            claim = await asyncio.shield(reservation)
        except asyncio.CancelledError:
            # A cancelled await does not imply that the SQLite reservation
            # did not commit. Wait for the shielded operation, then reopen only
            # its returned claim before propagating cancellation; a peer's
            # later attempt remains protected by _mark_pending's fence.
            try:
                claim = await asyncio.shield(reservation)
            except CreativePassportError:
                logger.warning(
                    "job_attempt_history_unreadable_during_cancellation job_id=%s; "
                    "no reservation claim was returned",
                    job_id,
                    exc_info=True,
                )
            except Exception:
                logger.exception("job_reservation_failed_during_cancellation job_id=%s", job_id)
            else:
                if claim is not None and await asyncio.to_thread(self._mark_pending, claim):
                    await self._record(
                        CausalEvent(
                            kind=EventKind.JOB_REOPENED,
                            job_id=job_id,
                            job_type=job_type,
                            idempotency_key=str(row["idempotency_key"] or ""),
                            attempt=claim.attempt,
                            status=JobStatus.PENDING.value,
                            payload_digest=payload_digest,
                            detail={"phase": "reservation_cancellation"},
                            occurred_at=_now(),
                        )
                    )
            raise
        except CreativePassportError:
            # Never execute a row whose queue-owned attempt evidence cannot
            # be decoded and extended atomically. Recovery leaves it pending
            # for repair; other jobs continue independently.
            logger.warning(
                "job_attempt_history_unreadable job_id=%s; reservation rolled back "
                "and job remains pending",
                job_id,
                exc_info=True,
            )
            return
        if claim is None:
            logger.info("job_reservation_rejected job_id=%s type=%s", job_id, job_type)
            return
        owner = asyncio.current_task()
        if owner is None:  # private worker entry point must be task-owned
            raise RuntimeError("job processing requires an asyncio task")
        self._local_claims[job_id] = (owner, claim)
        self._start_heartbeat(owner, claim)
        logger.info("job_processing job_id=%s type=%s attempt=%d", job_id, job_type, claim.attempt)
        await self._record(
            CausalEvent(
                kind=EventKind.JOB_RESERVED,
                job_id=job_id,
                job_type=job_type,
                idempotency_key=str(row["idempotency_key"] or ""),
                attempt=claim.attempt,
                status=JobStatus.PROCESSING.value,
                payload_digest=payload_digest,
                occurred_at=_now(),
            )
        )
        payload: dict[str, object] = {}
        trim_request = False
        source_snapshot: FileSnapshot | None = None
        confirmation_committed = False
        confirmation_publication: ArtifactPublication | None = None
        try:
            parsed = json.loads(str(row["payload_json"]))
            if not isinstance(parsed, dict):
                raise RuntimeError(f"invalid persisted payload for {job_id}")
            payload = {str(key): value for key, value in parsed.items()}
            trim_request = job_type == CREATIVE_RENDER_JOB_TYPE and is_timeline_trim_request(
                payload
            )
            if trim_request:
                if self._artifact_verifiers.get(CREATIVE_RENDER_JOB_TYPE) is None:
                    await self._fail_owned(
                        claim,
                        job_type,
                        payload,
                        "creative_passport_requires_artifact_verifier",
                        JobStatus.FAILED_TERMINAL,
                        None,
                    )
                    return
                prior = await asyncio.to_thread(self._find_verified_attempt, job_id, claim.attempt)
                if prior is not None:
                    if not await asyncio.to_thread(self._mark_verifying, claim):
                        self._log_rejected(job_id, claim, JobStatus.VERIFYING)
                        return
                    await self._record(
                        CausalEvent(
                            kind=EventKind.JOB_VERIFICATION_STARTED,
                            job_id=job_id,
                            job_type=job_type,
                            idempotency_key=str(row["idempotency_key"] or ""),
                            attempt=claim.attempt,
                            status=JobStatus.VERIFYING.value,
                            payload_digest=payload_digest,
                            occurred_at=_now(),
                        )
                    )
                    try:
                        prior_result, prior_passport, prior_attempt_id = await asyncio.to_thread(
                            self._reverify_candidate, dict(row), prior
                        )
                    except Exception as exc:  # noqa: BLE001 - corrupted evidence fails closed
                        await self._fail_owned(
                            claim,
                            job_type,
                            payload,
                            f"creative_passport_reconciliation_failed:{type(exc).__name__}",
                            JobStatus.FAILED_TERMINAL,
                            None,
                        )
                        return
                    # A verified attempt can be reused for recovery ONLY if its
                    # binding is still durable.  A superseded attempt loses its
                    # terminal CAS and its binding is retracted, but its
                    # verified passport/attempt record stays in the history; if
                    # this recovery path completed on that record without
                    # re-confirming, the job would reach COMPLETED with no
                    # binding (F1: recovery completes without bindings).  So
                    # re-commit the binding for THIS attempt before completion —
                    # idempotent when the canonical row still exists, and a fresh
                    # bind (adopting the canonical row) when it was retracted.
                    recovery_publication = self._artifact_publications.get(job_type)
                    if (
                        recovery_publication is not None
                        and recovery_publication.confirm is not None
                    ):
                        recovery_confirm_error = await self._confirm_safely(
                            recovery_publication, payload, prior_result, claim
                        )
                        if recovery_confirm_error is not None:
                            await self._fail_owned(
                                claim,
                                job_type,
                                payload,
                                f"recovery_binding_failed:{recovery_confirm_error}",
                                JobStatus.FAILED_TERMINAL,
                                None,
                            )
                            return
                        confirmation_committed = True
                        confirmation_publication = recovery_publication
                    if not await asyncio.to_thread(
                        self._mark_completed,
                        claim,
                        prior_result,
                        prior_passport,
                        "reconciled",
                        prior_attempt_id,
                    ):
                        self._log_rejected(job_id, claim, JobStatus.COMPLETED)
                        return
                    await self._record(
                        CausalEvent(
                            kind=EventKind.JOB_COMPLETED,
                            job_id=job_id,
                            job_type=job_type,
                            idempotency_key=str(row["idempotency_key"] or ""),
                            attempt=claim.attempt,
                            status=JobStatus.COMPLETED.value,
                            payload_digest=payload_digest,
                            result_digest=digest_of(prior_result),
                            detail={
                                **self._artifact_facts(prior_result),
                                "reconciled_from_attempt_id": prior_attempt_id,
                            },
                            occurred_at=_now(),
                        )
                    )
                    logger.info(
                        "job_reconciled_from_verified_attempt job_id=%s attempt=%d "
                        "source_attempt_id=%s",
                        job_id,
                        claim.attempt,
                        prior_attempt_id,
                    )
                    await self._notify_completion(
                        JobCompletion(
                            job_id=job_id,
                            job_type=job_type,
                            status=JobStatus.COMPLETED,
                            result=prior_result,
                            error=None,
                            payload=payload,
                        )
                    )
                    return
                typed_render_preflight = False
                try:
                    source_snapshot = await asyncio.to_thread(capture_trim_source, payload)
                except Exception as exc:  # noqa: BLE001 - preflight failures fail closed
                    if self._is_typed_render_preflight_error(exc):
                        # Preserve the real handler's public typed input failure,
                        # including its persisted result and translation.
                        typed_render_preflight = True
                        logger.info(
                            "creative_trim_source_typed_failure job_id=%s reason=%s",
                            job_id,
                            type(exc).__name__,
                        )
                    else:
                        error = (
                            typed_failure_error(exc.code)
                            if isinstance(exc, CreativeEvidenceTooLargeError)
                            else f"creative_passport_source_unavailable:{type(exc).__name__}"
                        )
                        await self._fail_owned(
                            claim,
                            job_type,
                            payload,
                            error,
                            JobStatus.FAILED_TERMINAL,
                            None,
                        )
                        return
                if source_snapshot is None and not typed_render_preflight:
                    await self._fail_owned(
                        claim,
                        job_type,
                        payload,
                        "creative_passport_source_unavailable:missing_snapshot",
                        JobStatus.FAILED_TERMINAL,
                        None,
                    )
                    return
                if self._sqlite_path == ":memory:" and not typed_render_preflight:
                    # A memory-only queue cannot durably bind row completion
                    # to the archived source/output/passport evidence. Reject
                    # before invoking the real render handler.
                    await self._fail_owned(
                        claim,
                        job_type,
                        payload,
                        "creative_passport_requires_file_backed_queue",
                        JobStatus.FAILED_TERMINAL,
                        None,
                    )
                    return
            # Queue-minted execution claim: installed only for the handler
            # invocation (and everything it spawns, including
            # ``asyncio.to_thread`` workers). It is evidence of the minted
            # token, not proof of current ownership — side effects still go
            # through the queue's fenced ownership check.
            context_token = _current_claim.set(claim)
            try:
                result = await handler(payload)
            finally:
                _current_claim.reset(context_token)
            if not isinstance(result, dict):
                raise TypeError("job handler must return a dictionary")
        except asyncio.CancelledError:
            # Cancellation is a process-lifecycle event, not a business
            # failure. Keep the row recoverable for the next process — but
            # only OUR row: a newer owner's execution (or a terminal row)
            # must never be reopened by a cancelled predecessor.
            if confirmation_committed and confirmation_publication is not None:
                # Shutdown cancelled us AFTER the confirmation hook committed the
                # durable binding but BEFORE the terminal CAS.  This attempt will
                # be reopened and re-run, so its committed binding must not
                # outlive it — otherwise the reopened job (and any recovery that
                # reconciles the attempt) would reach COMPLETED with a binding
                # from an execution that never completed.  Retract exactly this
                # attempt's row, scoped to its (job_id, attempt) fencing token,
                # before reopening the claim.
                await self._retract_confirmation_safely(
                    confirmation_publication, payload, result, claim
                )
            if not await asyncio.to_thread(self._mark_pending, claim):
                self._log_rejected(job_id, claim, JobStatus.PENDING)
            else:
                await self._record(
                    CausalEvent(
                        kind=EventKind.JOB_REOPENED,
                        job_id=job_id,
                        job_type=job_type,
                        idempotency_key=str(row["idempotency_key"] or ""),
                        attempt=claim.attempt,
                        status=JobStatus.PENDING.value,
                        payload_digest=payload_digest,
                        detail={"phase": "cancellation"},
                        occurred_at=_now(),
                    )
                )
            raise
        except Exception as exc:  # noqa: BLE001 - job failure must be persisted
            # Fail-closed conversion: classify and persist a failure status.
            status = failure_status(classify_exception(exc))
            await self._fail_owned(claim, job_type, payload, str(exc), status, None)
            return

        # GAP-A (task-181) + R4: a handler result that says success=False is
        # a FAILURE of the job — never COMPLETED, whatever any verifier would
        # answer about it.  The typed dialect keeps its code; a bare
        # ``{"success": False}`` is recorded as ``unspecified`` (TERMINAL).
        # The result payload is preserved so the notifier can translate it
        # and the audit chain can read it.
        code = failure_code_of(result)
        if code is not None:
            status = failure_status(classify_typed_code(code))
            await self._fail_owned(
                claim, job_type, payload, typed_failure_error(code), status, result
            )
            return

        verifier = self._artifact_verifiers.get(job_type)
        publication = self._artifact_publications.get(job_type)
        if verifier is None:
            # No verification contract for this job type: historical
            # semantics — the handler result is the completed result.
            final_result = result
            if not await asyncio.to_thread(self._mark_completed, claim, final_result):
                self._log_rejected(job_id, claim, JobStatus.COMPLETED)
                return
            await self._record(
                CausalEvent(
                    kind=EventKind.JOB_COMPLETED,
                    job_id=job_id,
                    job_type=job_type,
                    idempotency_key=str(payload.get("idempotency_key") or ""),
                    attempt=claim.attempt,
                    status=JobStatus.COMPLETED.value,
                    payload_digest=payload_digest,
                    result_digest=digest_of(final_result),
                    detail=self._artifact_facts(final_result),
                    occurred_at=_now(),
                )
            )
        else:
            # Execution success ≠ job success: verify the artifact
            # independently before the row may become terminal-success.
            if not await asyncio.to_thread(self._mark_verifying, claim):
                self._log_rejected(job_id, claim, JobStatus.VERIFYING)
                return  # row was reclaimed/reset elsewhere; not ours anymore
            logger.info("job_verifying job_id=%s type=%s", job_id, job_type)
            await self._record(
                CausalEvent(
                    kind=EventKind.JOB_VERIFICATION_STARTED,
                    job_id=job_id,
                    job_type=job_type,
                    idempotency_key=str(payload.get("idempotency_key") or ""),
                    attempt=claim.attempt,
                    status=JobStatus.VERIFYING.value,
                    payload_digest=payload_digest,
                    occurred_at=_now(),
                )
            )
            outcome = await self._verify_safely(verifier, payload, handler_result_view(result))
            published = False
            if outcome.ok and publication is not None:
                # Stage → verify → **publish atomically** → **re-probe** →
                # persist success (§4 order, task-181).  Publication is the
                # irreversible side effect: it runs only for the current
                # owner (fence re-checked right before it) and keeps the
                # previous artifact recoverable.
                result, outcome, published = await self._publish_and_reprobe(
                    claim, publication, verifier, payload, result
                )
            if outcome.ok:
                # Quarantined (``.staging``) artifacts: promote them to their
                # final path only NOW — the independent verifier has PASSed
                # this attempt's bytes and the promotion itself re-checks the
                # (job_id, attempt) fence before AND after the rename, fsyncs
                # the bytes and the destination directory, and re-verifies the
                # final pair BEFORE the row may become COMPLETED. A refused
                # verdict never gets here.
                try:
                    promoted_result = await asyncio.to_thread(
                        self._promote_staged_artifacts, claim, result, job_type
                    )
                except _PromotionRefused as exc:
                    # The final pair did not verify (or the rename failed and
                    # was rolled back): the destination was restored, the
                    # quarantine keeps the evidence, and the row can never
                    # become COMPLETED for these bytes.
                    logger.warning(
                        "staged promotion refused job_id=%s attempt=%d reason=%s",
                        job_id,
                        claim.attempt,
                        exc.reason,
                    )
                    await self._fail_owned(
                        claim,
                        job_type,
                        payload,
                        f"promotion_failed:{exc.reason}",
                        JobStatus.FAILED_TERMINAL,
                        result,
                    )
                    return
                if promoted_result is not None:
                    result = promoted_result
                from nexus_ai_agent.nagar.creative.handoff import STORYBOARD_RENDER_JOB_TYPE

                if job_type == STORYBOARD_RENDER_JOB_TYPE:
                    # The quarantine contract is mandatory end-to-end: the job
                    # may only complete when THIS attempt's promotion actually
                    # happened and its final pair is on disk. A silent ``None``
                    # (lost fence, vanished staging, forged result) must never
                    # reach COMPLETED or the approval finalization below.
                    final_out = result.get("final_output_path")
                    final_pp = result.get("final_passport_path")
                    published = (
                        isinstance(final_out, str)
                        and isinstance(final_pp, str)
                        and Path(final_out).is_file()
                        and Path(final_pp).is_file()
                    )
                    if promoted_result is None or not published:
                        await self._fail_owned(
                            claim,
                            job_type,
                            payload,
                            "promotion_failed:promotion_not_performed",
                            JobStatus.FAILED_TERMINAL,
                            result,
                        )
                        return
                stored_passport: str | None = None
                final_result = {**result, VERIFICATION_RESULT_KEY: outcome.block}
                if trim_request:
                    try:
                        if self._sqlite_path == ":memory:":
                            raise CreativePassportError(
                                "timeline.trim passport requires a file-backed SQLite queue"
                            )
                        identity = RequestIdentity(
                            request_id=str(row["request_id"]),
                            request_fingerprint=str(row["request_fingerprint"]),
                            transaction_id=str(row["transaction_id"]),
                        )
                        archived = await asyncio.to_thread(
                            archive_trim_evidence,
                            artifact_root=self._artifact_root,
                            job_id=job_id,
                            attempt_number=claim.attempt,
                            attempt_identifier=creative_attempt_id(job_id, claim.attempt),
                            identity=identity,
                            payload=payload,
                            result=result,
                            verification=outcome.block,
                            source_snapshot=source_snapshot,
                            verifier=verifier,
                        )
                        final_result = {
                            **archived.result,
                            VERIFICATION_RESULT_KEY: archived.verification,
                        }
                        stored_passport = passport_json(archived.passport)
                        if not await asyncio.to_thread(
                            self._record_verified_attempt,
                            claim,
                            final_result,
                            archived.verification,
                            archived.execution_evidence,
                            stored_passport,
                        ):
                            self._log_rejected(job_id, claim, JobStatus.VERIFYING)
                            return
                        final_result["artifact_passport_id"] = archived.passport.passport_id
                        # The verified-asset registration binds the *durable* passport
                        # bytes, not the in-memory object: digests of the stored JSON are
                        # what a later reader can independently re-derive.
                        final_result["artifact_passport_digest"] = (
                            "sha256:" + hashlib.sha256(stored_passport.encode("utf-8")).hexdigest()
                        )
                    except Exception as exc:  # noqa: BLE001 - evidence persistence fails closed
                        logger.warning(
                            "creative_passport_persistence_failed job_id=%s reason=%s",
                            job_id,
                            type(exc).__name__,
                            exc_info=True,
                        )
                        error = (
                            typed_failure_error(exc.code)
                            if isinstance(exc, CreativeEvidenceTooLargeError)
                            else f"creative_passport_failed:{type(exc).__name__}"
                        )
                        await self._fail_owned(
                            claim,
                            job_type,
                            payload,
                            error,
                            JobStatus.FAILED_TERMINAL,
                            None,
                        )
                        return
                # Mandatory durable confirmation (task-282 Slice 2): the
                # artifact→revision binding is committed HERE — after the
                # independent verification, the atomic publication and the
                # passport/attempt checkpoint, and immediately before the
                # COMPLETED commit — never inside the worker.  It is the LAST
                # durable side effect before the terminal CAS, so the only exit
                # that can leave a committed binding behind is a lost terminal
                # CAS, which is handled by the token-scoped retraction below.  A
                # refusal (or crash) fails the job closed and retracts this
                # attempt, so a rejected artifact can never leave a binding.
                if publication is not None and publication.confirm is not None:
                    # Fence re-check at the commit boundary.  The binding is a
                    # durable side effect, so a superseded attempt must never
                    # commit it: ownership was last read before the (irreversible)
                    # publication, and the re-probe window between that check and
                    # here is the classic plain-filesystem fencing limit.  Re-read
                    # the fence now so an attempt that lost the row can commit no
                    # provenance and can reach no COMPLETED (it owns nothing).
                    if not await asyncio.to_thread(
                        self._owns_execution, claim, JobStatus.VERIFYING
                    ):
                        self._log_rejected(job_id, claim, JobStatus.COMPLETED)
                        return
                    confirm_error = await self._confirm_safely(
                        publication, payload, final_result, claim
                    )
                    if confirm_error is not None:
                        # The confirmation may have COMMITTED the binding and
                        # then raised (a partial failure: the row is durable but
                        # the callback reported an error).  Retract exactly this
                        # attempt's row before failing the job — scoped to the
                        # (job_id, attempt) fencing token — so a failed execution
                        # never leaves a committed binding behind.  This is a
                        # no-op when nothing was committed (the common case).
                        await self._retract_confirmation_safely(publication, payload, result, claim)
                        retract_context = dict(result)
                        retract_context["_queue_job_id"] = claim.job_id
                        retract_context["_queue_attempt"] = claim.attempt
                        await asyncio.to_thread(publication.retract, payload, retract_context)
                        status = failure_status(classify_verification_reason(confirm_error))
                        await self._fail_owned(
                            claim,
                            job_type,
                            payload,
                            f"confirmation_failed:{confirm_error}",
                            status,
                            None,
                        )
                        return
                    confirmation_committed = True
                    confirmation_publication = publication
                if stored_passport is None:
                    committed = await asyncio.to_thread(self._mark_completed, claim, final_result)
                else:
                    committed = await asyncio.to_thread(
                        self._mark_completed, claim, final_result, stored_passport
                    )
                if not committed:
                    # Durable commit refused: we are no longer the owner.  The
                    # confirmation may already have committed a durable side
                    # effect (a takeover that landed *inside* the confirm
                    # window), so retract exactly the row THIS attempt wrote —
                    # scoped by the queue-minted fencing token, never a
                    # successor's.  Then: no notification, no filesystem action;
                    # the current owner decides the fate of the destination.
                    if publication is not None and publication.confirm is not None:
                        await self._retract_confirmation_safely(publication, payload, result, claim)
                    self._log_rejected(job_id, claim, JobStatus.COMPLETED)
                    return
                await self._record(
                    CausalEvent(
                        kind=EventKind.JOB_COMPLETED,
                        job_id=job_id,
                        job_type=job_type,
                        idempotency_key=str(payload.get("idempotency_key") or ""),
                        attempt=claim.attempt,
                        status=JobStatus.COMPLETED.value,
                        payload_digest=payload_digest,
                        result_digest=digest_of(final_result),
                        detail=self._artifact_facts(final_result),
                        occurred_at=_now(),
                    )
                )
                if publication is not None and publication.finalize is not None and published:
                    await self._finalize_safely(publication, payload, result, claim)
                # Approval-reservation finalization (storyboard-render style
                # approvals): the job is durably COMPLETED, so the consumed
                # approval's reservation can be closed for this exact
                # (job_id, attempt) fencing token. Idempotent; a skip is
                # logged degradation, never a job outcome — startup
                # reconciliation retries it.
                await asyncio.to_thread(
                    self._finalize_approval_reservation, job_type, job_id, claim, final_result
                )
            else:
                if publication is not None and outcome.reason_code != "stale_execution":
                    # A refusal retracts this attempt (staged temp before
                    # publication; restore of the previous artifact after
                    # a refused re-probe).  A fenced-off execution retracts
                    # nothing: the destination is not its to touch.
                    retract_context = dict(result)
                    retract_context["_queue_job_id"] = claim.job_id
                    retract_context["_queue_attempt"] = claim.attempt
                    await asyncio.to_thread(publication.retract, payload, retract_context)
                reason = str(outcome.reason_code)
                status = failure_status(classify_verification_reason(reason))
                await self._fail_owned(
                    claim, job_type, payload, f"verification_failed:{reason}", status, None
                )
                return

        logger.info("job_completed job_id=%s type=%s attempt=%d", job_id, job_type, claim.attempt)
        await self._notify_completion(
            JobCompletion(
                job_id=job_id,
                job_type=job_type,
                status=JobStatus.COMPLETED,
                result=final_result,
                error=None,
                payload=payload,
            )
        )

    async def _fail_owned(
        self,
        claim: ExecutionClaim,
        job_type: str,
        payload: dict[str, object],
        error: str,
        status: JobStatus,
        result: dict[str, object] | None,
    ) -> None:
        """Persist a classified failure for OUR execution, then announce it.

        The fenced CAS is the durable truth: if it is rejected (the row was
        taken over or is already terminal), nothing is announced — the
        current owner reports its own outcome.
        """
        if not await asyncio.to_thread(self._mark_failed, claim, error, status, result):
            self._log_rejected(claim.job_id, claim, status)
            return
        await self._record(
            CausalEvent(
                kind=EventKind.JOB_FAILED,
                job_id=claim.job_id,
                job_type=job_type,
                idempotency_key=str(payload.get("idempotency_key") or ""),
                attempt=claim.attempt,
                status=status.value,
                error=error,
                payload_digest=digest_of(payload) if payload else None,
                result_digest=digest_of(result) if isinstance(result, dict) else None,
                occurred_at=_now(),
            )
        )
        logger.info(
            "job_failed job_id=%s type=%s status=%s error=%s attempt=%d",
            claim.job_id,
            job_type,
            status.value,
            error,
            claim.attempt,
        )
        await self._notify_completion(
            JobCompletion(
                job_id=claim.job_id,
                job_type=job_type,
                status=status,
                result=result,
                error=error,
                payload=payload,
            )
        )

    @staticmethod
    def _log_rejected(job_id: str, claim: ExecutionClaim | None, target: JobStatus) -> None:
        logger.warning(
            "job_transition_rejected job_id=%s attempt=%s target=%s "
            "(stale execution: row reclaimed, superseded or terminal — no side effect)",
            job_id,
            claim.attempt if claim is not None else "unclaimed",
            target.value,
        )

    async def _publish_in_thread(
        self,
        publication: ArtifactPublication,
        payload: dict[str, object],
        publish_context: dict[str, object],
    ) -> dict[str, object]:
        """Run one ``publication.publish`` on a tracked executor thread.

        Two details make cancellation safe:

        * the future handed back by ``run_in_executor`` is the *asyncio*
          wrapper.  Cancelling the awaiting task cancels that wrapper — it
          becomes ``done`` while the thread is still running — so the await is
          wrapped in :func:`asyncio.shield`, which cancels only the outer
          await and leaves the wrapper (and therefore the drain handle) alive;
        * the future is registered *before* the first await and unregistered by
          its done-callback, i.e. when the thread has really finished.  A
          cancelled awaiter therefore cannot drop a publication from
          :meth:`_drain_publications`.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, object]] = loop.run_in_executor(
            None, publication.publish, payload, publish_context
        )
        self._publication_threads.add(future)
        future.add_done_callback(self._publication_settled)
        return await asyncio.shield(future)

    def _publication_settled(self, future: asyncio.Future[dict[str, object]]) -> None:
        """Forget a finished publication and consume its outcome.

        Retrieving the exception keeps a publication failure that nobody is
        left to await from surfacing as an unhandled-future warning.
        """
        self._publication_threads.discard(future)
        if future.cancelled():
            return
        try:
            future.exception()
        except Exception:  # noqa: BLE001 - the outcome is consumed, not re-raised
            pass

    async def _drain_publications(self) -> None:
        """Wait for every in-flight publication thread to finish.

        Called by :meth:`shutdown` *after* worker tasks are cancelled and
        gathered but *before* the process lock is released.  A publication is
        finite filesystem work (stage → rename → backup prune), so waiting on
        it is bounded by that work; refusing to wait is what allowed an old
        owner's rename to race a new owner.
        """
        while True:
            pending = list(self._publication_threads)
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)
            # Every publication is started by a worker task, and every worker
            # task has already finished here; the set is normally empty now.
            # The loop just guards against a done-callback racing this read.
            if not self._publication_threads:
                return

    async def _publish_and_reprobe(
        self,
        claim: ExecutionClaim,
        publication: ArtifactPublication,
        verifier: ArtifactVerifier,
        payload: dict[str, object],
        result: dict[str, object],
    ) -> tuple[dict[str, object], VerificationOutcome, bool]:
        """Atomic publication + independent re-probe of the published bytes.

        Returns ``(result, outcome, published)``.  Side-effect fencing: the
        ownership of the row is re-read immediately before ``publish`` (the
        last check before the irreversible filesystem step); a stale
        execution gets ``stale_execution`` and publishes nothing.  The
        residual window between this check and the rename is the classic
        fencing limit of a plain filesystem (no token-aware storage); it is
        documented in JOB_LIFECYCLE.md §4 and bounded by the takeover rule
        (only startup recovery / expiry-gated reclaim can move a live row).
        """
        if self._publishing_closed:
            # Shutdown already started: publishing now could rename an
            # artifact for this attempt *after* the process lock is released
            # and a successor owns the queue.  Fail closed instead — the row
            # is reopened by shutdown and recovery re-runs it.
            return (
                result,
                VerificationOutcome(
                    ok=False,
                    reason_code="shutdown_in_progress",
                    summary={
                        "status": "failed",
                        "reason_code": "shutdown_in_progress",
                        "detail": "shutdown started before publication; nothing published",
                    },
                ),
                False,
            )
        if not await asyncio.to_thread(self._owns_execution, claim, JobStatus.VERIFYING):
            return (
                result,
                VerificationOutcome(
                    ok=False,
                    reason_code="stale_execution",
                    summary={
                        "status": "failed",
                        "reason_code": "stale_execution",
                        "detail": "execution superseded before publication; nothing published",
                    },
                ),
                False,
            )
        # Inject the queue-minted execution identity into the publication
        # context (task-255 Phase 2 Limitation A). The callback receives the
        # authoritative job_id and attempt (fencing token) minted by the
        # reservation CAS — never a derived hash or a payload-constructed
        # identity.  The ``_queue_`` prefix marks these as queue-internal
        # metadata; the callback reads them and the published result carries
        # them as provenance.
        publish_context = dict(result)
        publish_context["_queue_job_id"] = claim.job_id
        publish_context["_queue_attempt"] = claim.attempt
        publish_context["_queue_attempt_epoch"] = claim.attempt
        publish_context["_queue_attempt_id"] = creative_attempt_id(claim.job_id, claim.attempt)
        # The publication adapter performs this authoritative CAS read at the
        # last responsible moment, after it has staged and hashed private bytes.
        publish_context["_queue_fence_check"] = lambda: self._owns_execution(
            claim, JobStatus.VERIFYING
        )
        try:
            patch = await self._publish_in_thread(publication, payload, publish_context)
        except FencedAttemptCommitError as exc:
            logger.warning("artifact publish fenced out job_id=%s reason=%s", claim.job_id, exc)
            return (
                result,
                VerificationOutcome(
                    ok=False,
                    reason_code="stale_execution",
                    summary={
                        "status": "failed",
                        "reason_code": "stale_execution",
                        "detail": str(exc),
                    },
                ),
                False,
            )
        except Exception as exc:  # noqa: BLE001 - publication failure is a refusal
            logger.warning("artifact publish failed; keeping staged temp retracted: %s", exc)
            return (
                result,
                VerificationOutcome(
                    ok=False,
                    reason_code="publish_failed",
                    summary={
                        "status": "failed",
                        "reason_code": "publish_failed",
                        "detail": str(exc),
                    },
                ),
                False,
            )
        published = {**result, **patch}
        # The re-probe answers a different question than the pre-publish check:
        # "do the bytes now on disk still satisfy the claim?" The artifact no
        # longer lives at its workspace name (the publication renamed it into
        # the fenced job namespace), so the queue — which performed that
        # rename — tells the verifier that this is a post-publish probe. The
        # marker is added here, after the handler's own claim was stripped.
        reprobe_view = {**handler_result_view(result), **patch, "_queue_post_publish": True}
        reprobed = await self._verify_safely(verifier, payload, reprobe_view)
        if not reprobed.ok:
            reason = reprobed.reason_code or "reprobe_failed"
            return (
                published,
                VerificationOutcome(
                    ok=False,
                    reason_code="reprobe_failed",
                    summary={
                        "status": "failed",
                        "reason_code": "reprobe_failed",
                        "detail": f"published artifact failed re-probe ({reason})",
                    },
                ),
                True,
            )
        return published, reprobed, True

    async def _finalize_safely(
        self,
        publication: ArtifactPublication,
        payload: dict[str, object],
        result: dict[str, object],
        claim: ExecutionClaim | None = None,
    ) -> None:
        """Drop the publication backup after the durable commit (never fatal).

        When ``claim`` is provided, the queue-minted execution identity is
        injected into the finalize context so the callback can scope its
        cleanup to the correct attempt (task-255 Phase 2 Limitation A).
        """
        assert publication.finalize is not None
        finalize_context = dict(result)
        if claim is not None:
            finalize_context["_queue_job_id"] = claim.job_id
            finalize_context["_queue_attempt"] = claim.attempt
            finalize_context["_queue_attempt_epoch"] = claim.attempt
            finalize_context["_queue_attempt_id"] = creative_attempt_id(claim.job_id, claim.attempt)
        try:
            await asyncio.to_thread(publication.finalize, payload, finalize_context)
        except Exception:  # noqa: BLE001 - the job is already durably COMPLETED
            logger.warning("artifact publication finalize failed (backup left)", exc_info=True)

    def _promote_staged_artifacts(
        self,
        claim: ExecutionClaim,
        result: dict[str, object],
        job_type: str,
    ) -> dict[str, object] | None:
        """Atomically publish a verified attempt's quarantined artifacts.

        Runs ONLY after the independent verifier answered ``PASS`` and only
        while this execution still owns the row (the ``(job_id, attempt)``
        fence is re-checked here, in the idempotent branch, and again after
        the rename). The ``.staging`` quarantine files are flushed
        (``fsync``), any leftovers of an earlier interrupted promotion at the
        destination are reconciled away, the previous generation at the
        destination is moved aside in the same directory, the quarantined
        pair is renamed into place with :func:`os.replace` (same-filesystem
        atomic rename), the destination directory is ``fsync``-ed, and the
        FINAL pair is re-verified BEFORE the row may become ``COMPLETED``.
        A ``VIOLATED``/``UNOBSERVED`` verdict never reaches this method: the
        quarantined files stay in the attempt's quarantine directory.

        Fail-closed for quarantined job types (``storyboard_render``): a
        result that carries no valid quarantine contract — or whose staged
        files vanished while no matching final pair exists — raises
        :class:`_PromotionRefused` instead of quietly returning ``None``.
        The idempotent re-entry branch is locked to THIS attempt's identity:
        a surviving final pair must verify AND match the result's own
        ``job_id``/``output_sha256``/``render_profile_hash``.

        Durability and rollback: if the second rename, the directory fsync or
        the post-promotion verification fails, the incomplete generation is
        moved back to its quarantine and the previous generation is restored —
        a new MP4 can never rest beside an old passport, and an unverified
        pair can never stay published (:class:`_PromotionRefused` then fails
        the job closed).

        Returns the updated result, or ``None`` when the result carries no
        quarantine contract for a non-quarantined job type, or the fence was
        lost (the row is no longer this attempt's — the caller then fails the
        job closed for quarantined types; the terminal CAS refuses anyway).
        """
        from nexus_ai_agent.nagar.creative.handoff import STORYBOARD_RENDER_JOB_TYPE

        quarantine_contract = job_type == STORYBOARD_RENDER_JOB_TYPE
        staged_output = result.get("staged_output_path")
        staged_passport = result.get("staged_passport_path")
        final_output = result.get("final_output_path")
        final_passport = result.get("final_passport_path")
        if not (
            isinstance(staged_output, str)
            and staged_output
            and isinstance(staged_passport, str)
            and staged_passport
            and isinstance(final_output, str)
            and final_output
            and isinstance(final_passport, str)
            and final_passport
        ):
            if quarantine_contract:
                # A storyboard result without the quarantine contract can
                # never be trusted to have published anything: fail closed.
                raise _PromotionRefused("staged_artifacts_missing_or_unpromoted")
            return None  # not a quarantined result: nothing to promote
        staged_out_path = Path(staged_output)
        staged_pp_path = Path(staged_passport)
        final_out_path = Path(final_output)
        final_pp_path = Path(final_passport)
        if staged_out_path == final_out_path:
            if quarantine_contract:
                # The quarantine contract guarantees staged != final; equality
                # means the pair was never quarantined at all.
                raise _PromotionRefused("staged_artifacts_missing_or_unpromoted")
            return None  # already at its final path
        with self._acquire_promotion_path_lock(final_out_path):
            if not self._owns_execution(claim, JobStatus.VERIFYING):
                # Ownership was lost between the PASS verdict and this rename:
                # a superseded attempt must never publish over a newer owner's
                # destination. The terminal CAS below refuses it as well.
                self._log_rejected(claim.job_id, claim, JobStatus.COMPLETED)
                return None
            # Repair the destination of any promotion that died between its two
            # renames (an orphaned MP4, or the previous generation parked in
            # ``*.promote-backup`` files) before this attempt publishes over it.
            self._reconcile_interrupted_promotion_backups(final_out_path, final_pp_path)
            if not staged_out_path.is_file() or not staged_pp_path.is_file():
                if final_out_path.is_file() and final_pp_path.is_file():
                    # Idempotent re-entry: an earlier pass already promoted this
                    # attempt (e.g. a redelivered completion). The fence is
                    # re-read NOW, and the surviving pair must verify AND be this
                    # exact render's — an older generation sitting at the final
                    # path is a mismatch, never a silent success.
                    if not self._owns_execution(claim, JobStatus.VERIFYING):
                        self._log_rejected(claim.job_id, claim, JobStatus.COMPLETED)
                        return None
                    reason = self._verify_idempotent_pair(
                        job_type, claim, result, final_out_path, final_pp_path
                    )
                    if reason is not None:
                        raise _PromotionRefused(reason)
                    updated = dict(result)
                    updated["output_path"] = str(final_out_path)
                    return updated
                if quarantine_contract:
                    # Staged files vanished and no complete final pair exists:
                    # nothing verifiable remains of this attempt — fail closed.
                    raise _PromotionRefused("staged_artifacts_missing_or_unpromoted")
                logger.warning(
                    "staged artifacts missing at promotion job_id=%s attempt=%d",
                    claim.job_id,
                    claim.attempt,
                )
                return None
            for final in (final_out_path, final_pp_path):
                final.parent.mkdir(parents=True, exist_ok=True)
            # 1. Durability of the quarantined bytes: flush them BEFORE any rename,
            #    so the promoted generation can never be a partially-written file.
            _fsync_file(staged_out_path)
            _fsync_file(staged_pp_path)
            # Inode fence: the quarantined files' identities, recorded before any
            # rename, decide which destination entries this attempt may roll back.
            identities = (_file_identity(staged_out_path), _file_identity(staged_pp_path))
            # 2. Transactional pair promotion: move any previous generation aside
            #    (same directory → atomic renames) so a failed second rename, a
            #    failed fsync or a failed post-promotion verification can restore
            #    the exact previous pair.
            backups: list[tuple[Path, Path]] = []
            try:
                for final in (final_out_path, final_pp_path):
                    if final.exists():
                        backup = final.with_name(f"{final.name}.promote-backup")
                        os.replace(final, backup)
                        backups.append((final, backup))
                os.replace(staged_out_path, final_out_path)
                # Crash-injection point: the MP4 has landed, the passport has not.
                if self._between_promote_replaces_hook is not None:
                    self._between_promote_replaces_hook()
                os.replace(staged_pp_path, final_pp_path)
                _fsync_directory(final_out_path.parent)
                # 3. Post-promotion final verification, BEFORE the row may become
                #    COMPLETED: the destination pair must re-verify (v2 passport
                #    seal + shot tree + the destination MP4's own digest).
                reason = self._verify_promoted_pair(job_type, final_out_path, final_pp_path)
                if reason is not None:
                    raise _PromotionRefused(reason)
            except _PromotionRefused:
                self._rollback_promotion(
                    claim,
                    staged_out_path,
                    staged_pp_path,
                    final_out_path,
                    final_pp_path,
                    backups,
                    identities,
                )
                raise
            except OSError as exc:
                self._rollback_promotion(
                    claim,
                    staged_out_path,
                    staged_pp_path,
                    final_out_path,
                    final_pp_path,
                    backups,
                    identities,
                )
                raise _PromotionRefused(f"promotion_os_error:{type(exc).__name__}") from exc
            # 4. Ownership AFTER promotion: if the row was taken over in the
            #    rename window, this attempt must not keep the publication. The
            #    successor's own transactional promote replaces the pair, and the
            #    terminal CAS below refuses COMPLETED for this attempt anyway.
            if not self._owns_execution(claim, JobStatus.VERIFYING):
                # The ownership was lost while the new pair was in place: this
                # superseded attempt's bytes must not stay published. The quarantine
                # gets them back and the previous generation is restored, so the
                # successor starts from the exact destination it expects.
                self._log_rejected(claim.job_id, claim, JobStatus.COMPLETED)
                self._rollback_promotion(
                    claim,
                    staged_out_path,
                    staged_pp_path,
                    final_out_path,
                    final_pp_path,
                    backups,
                    identities,
                )
                return None
            # 5. Success: the previous generation is no longer needed.
            for _final, backup in backups:
                try:
                    backup.unlink(missing_ok=True)
                except OSError:  # pragma: no cover - best-effort cleanup
                    logger.warning("promotion backup could not be removed: %s", backup)
            _fsync_directory(final_out_path.parent)
            updated = dict(result)
            updated["output_path"] = str(final_out_path)
            return updated

    @contextmanager
    def _acquire_promotion_path_lock(self, final_out_path: Path) -> Iterator[None]:
        """Exclusive lock of one destination, across threads AND processes.

        The in-process half is a per-path re-entrant lock keyed by the final
        path, so promotions of two DIFFERENT destinations never serialize each
        other, while two attempts on the SAME destination are fully ordered.
        The cross-process half — taken only on platforms that provide
        ``fcntl`` — is an ``flock`` on a sibling lock file, which serializes
        promoters of the same final path even when they are different
        processes or different queue instances. A platform without ``fcntl``
        still gets the in-process mutual exclusion; the queue's exclusive
        process ownership (``acquire_ownership``) already refuses to start
        there, so no second process can be promoting in parallel anyway.
        Nested use by the same destination (promotion → its own
        reconciliation) re-enters without re-locking: a second ``flock`` on a
        new descriptor in the same process would deadlock against the first.
        """
        key = str(final_out_path.parent / f".{final_out_path.name}.promote.lock")
        with self._promotion_lock:
            path_lock = self._promotion_path_locks.setdefault(key, threading.RLock())
            self._promotion_path_lock_refs[key] = self._promotion_path_lock_refs.get(key, 0) + 1

        acquired = False
        lock_fd: int | None = None
        try:
            path_lock.acquire()
            acquired = True
            depth = self._held_promotion_locks.get(key, 0)
            if depth:
                self._held_promotion_locks[key] = depth + 1
                try:
                    yield
                finally:
                    self._held_promotion_locks[key] = depth
                return

            if _HAS_FCNTL and fcntl is not None:
                try:
                    lock_fd = os.open(
                        key, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600
                    )
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                except OSError as exc:
                    raise _PromotionRefused("promotion_lock_unavailable") from exc
            self._held_promotion_locks[key] = 1
            try:
                yield
            finally:
                self._held_promotion_locks.pop(key, None)
        finally:
            try:
                if lock_fd is not None:
                    os.close(lock_fd)
            finally:
                try:
                    if acquired:
                        path_lock.release()
                finally:
                    with self._promotion_lock:
                        remaining = self._promotion_path_lock_refs.get(key, 0) - 1
                        if remaining <= 0 and self._promotion_path_locks.get(key) is path_lock:
                            self._promotion_path_locks.pop(key, None)
                            self._promotion_path_lock_refs.pop(key, None)
                        else:
                            self._promotion_path_lock_refs[key] = remaining

    def _verify_idempotent_pair(
        self,
        job_type: str,
        claim: ExecutionClaim,
        result: dict[str, object],
        final_output: Path,
        final_passport: Path,
    ) -> str | None:
        """Idempotent-re-entry gate; ``None`` means the pair is THIS attempt's.

        The surviving destination pair must first re-verify exactly like a
        fresh promotion; its sealed identity (``job_id``, ``output_sha256``
        and — when the attempt's result carries one — ``render_profile_hash``)
        must then match the values THIS attempt produced. A final pair left by
        an older attempt or a different render is a mismatch, never a success.
        """
        reason = self._verify_promoted_pair(job_type, final_output, final_passport)
        if reason is not None:
            return reason
        from nexus_ai_agent.nagar.creative.handoff import STORYBOARD_RENDER_JOB_TYPE

        if job_type != STORYBOARD_RENDER_JOB_TYPE:
            return None
        try:
            passport = json.loads(final_passport.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "idempotent_pair_identity_mismatch"
        if not isinstance(passport, dict):
            return "idempotent_pair_identity_mismatch"
        sealed: list[tuple[object, object]] = [
            (passport.get("job_id"), result.get("job_id")),
            (passport.get("output_sha256"), result.get("output_sha256")),
        ]
        claimed_profile = result.get("render_profile_hash")
        if isinstance(claimed_profile, str) and claimed_profile:
            sealed.append((passport.get("render_profile_hash"), claimed_profile))
        for passport_value, attempt_value in sealed:
            if passport_value != attempt_value:
                logger.warning(
                    "idempotent pair identity mismatch job_id=%s attempt=%d",
                    claim.job_id,
                    claim.attempt,
                )
                return "idempotent_pair_identity_mismatch"
        return None

    def _reconcile_interrupted_promotion_backups(
        self, final_out_path: Path, final_pp_path: Path
    ) -> None:
        """Repair the destination of a promotion that died between its renames.

        :func:`_promote_staged_artifacts` parks BOTH previous files
        (``*.promote-backup``) before its first rename, so a crash can leave:
        only parked backups (no new generation landed); a new MP4 without its
        passport; or a complete new pair that was never verified. Reconciliation
        never trusts a half-landed pair:

        - a destination pair that is complete AND re-verifies (``PASS``) is the
          generation that the crashed promotion published: only the parked
          backups are dropped;
        - otherwise the parked previous generation is restored file-by-file with
          :func:`os.replace`, and if the restored destination still does not
          verify as one complete pair, the destination files are removed so no
          mixed (chimeric) generation can ever be served.

        Fail-closed: an ``OSError`` during restoration, or a backup that is still
        parked afterwards, raises :class:`_PromotionRefused` — never a silent
        return. The quarantine (``.staging``) is not touched here.
        """
        if not final_out_path.parent.is_dir():
            return  # no destination directory means no parked generation either
        try:
            with self._acquire_promotion_path_lock(final_out_path):
                self._reconcile_destination_locked(final_out_path, final_pp_path)
        except OSError as exc:
            raise _PromotionRefused("reconcile_interrupted_backup_failed") from exc

    def _reconcile_destination_locked(self, final_out_path: Path, final_pp_path: Path) -> None:
        """The reconciliation body; the caller holds this destination's locks."""
        from nexus_ai_agent.nagar.creative.handoff import STORYBOARD_RENDER_JOB_TYPE

        backup_out = final_out_path.with_name(f"{final_out_path.name}.promote-backup")
        backup_pp = final_pp_path.with_name(f"{final_pp_path.name}.promote-backup")
        if not (backup_out.exists() or backup_pp.exists()):
            # No parked generation: the only possible leftover is an MP4 that
            # lost its passport to the crash — an inconsistent destination.
            if final_out_path.exists() and not final_pp_path.exists():
                final_out_path.unlink(missing_ok=True)
                _fsync_directory(final_out_path.parent)
            return
        complete = final_out_path.is_file() and final_pp_path.is_file()
        if complete and (
            self._verify_promoted_pair(STORYBOARD_RENDER_JOB_TYPE, final_out_path, final_pp_path)
            is None
        ):
            # The crashed promotion had landed and verified a whole pair:
            # keep it, and drop only the parked previous generation.
            backup_out.unlink(missing_ok=True)
            backup_pp.unlink(missing_ok=True)
        else:
            # Not a verified complete pair: put the previous generation back,
            # file by file, exactly where each parked file came from.
            for final, backup in ((final_out_path, backup_out), (final_pp_path, backup_pp)):
                if backup.is_file():
                    os.replace(backup, final)
            _fsync_directory(final_out_path.parent)
            restored = (
                final_out_path.is_file()
                and final_pp_path.is_file()
                and self._verify_promoted_pair(
                    STORYBOARD_RENDER_JOB_TYPE, final_out_path, final_pp_path
                )
                is None
            )
            if not restored:
                # No verifiable pair remains: fail closed by removing what is
                # left at the destination (downloads then refuse with 409).
                final_out_path.unlink(missing_ok=True)
                final_pp_path.unlink(missing_ok=True)
        _fsync_directory(final_out_path.parent)
        if backup_out.exists() or backup_pp.exists():
            raise _PromotionRefused("reconcile_interrupted_backup_failed")

    def _reconcile_storyboard_promotion_backups(self) -> int:
        """Startup sweep of storyboard destinations for interrupted promotions.

        Rows whose ``result_json`` records final paths get their destination
        reconciled (a no-op for every consistent pair). A row that died
        between the two renames has no result yet — its destination is
        repaired at the start of the successor attempt's own promotion.
        """
        from nexus_ai_agent.nagar.creative.handoff import STORYBOARD_RENDER_JOB_TYPE

        with self._db_lock, self._connection() as connection:
            rows = connection.execute(
                "SELECT result_json FROM nexus_job_queue "
                "WHERE job_type = ? AND result_json IS NOT NULL",
                (STORYBOARD_RENDER_JOB_TYPE,),
            ).fetchall()
        swept = 0
        for row in rows:
            try:
                parsed = json.loads(str(row["result_json"] or ""))
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            final_output = parsed.get("final_output_path")
            final_passport = parsed.get("final_passport_path")
            if not (
                isinstance(final_output, str)
                and final_output
                and isinstance(final_passport, str)
                and final_passport
            ):
                continue
            try:
                self._reconcile_interrupted_promotion_backups(
                    Path(final_output), Path(final_passport)
                )
            except _PromotionRefused as exc:
                # Never counted as swept: the destination stays unverified and
                # its download is refused (the passport gate fails closed).
                logger.error(
                    "storyboard promotion backup reconciliation refused reason=%s destination=%s",
                    exc.reason,
                    final_output,
                )
                continue
            swept += 1
        return swept

    def _verify_promoted_pair(
        self, job_type: str, final_output: Path, final_passport: Path
    ) -> str | None:
        """Post-promotion gate: re-verify the FINAL pair; ``None`` means PASS."""
        from nexus_ai_agent.nagar.creative.handoff import STORYBOARD_RENDER_JOB_TYPE

        if job_type != STORYBOARD_RENDER_JOB_TYPE:
            return None  # no sealed-pair contract for this job type
        from nexus_ai_agent.creative.storyboard_jobs import verify_storyboard_final_pair

        return verify_storyboard_final_pair(final_output, final_passport)

    def _rollback_promotion(  # noqa: PLR0913 - explicit rollback geometry
        self,
        claim: ExecutionClaim,
        staged_out_path: Path,
        staged_pp_path: Path,
        final_out_path: Path,
        final_pp_path: Path,
        backups: list[tuple[Path, Path]],
        identities: tuple[tuple[int, int] | None, tuple[int, int] | None],
    ) -> None:
        """Undo a promotion of THIS attempt, and only what is provably its own.

        A destination entry carrying the quarantined file's recorded
        ``(st_dev, st_ino)`` is this attempt's bytes and returns to quarantine.
        An entry with another inode was written by a newer attempt: it is never
        moved, overwritten or removed, and the previous generation parked for
        it stays parked for the reconciliation that owns that destination.
        """
        try:
            for staged, final, expected in (
                (staged_out_path, final_out_path, identities[0]),
                (staged_pp_path, final_pp_path, identities[1]),
            ):
                if expected is not None and _file_identity(final) == expected:
                    os.replace(final, staged)
                elif _file_identity(final) is not None:
                    logger.warning(
                        "destination owned by a newer attempt, left untouched: %s", final
                    )
            _fsync_directory(final_out_path.parent)
            for final, backup in backups:
                if not backup.is_file():
                    continue
                if _file_identity(final) is None:
                    os.replace(backup, final)
                else:
                    logger.warning("previous generation kept parked for a newer owner: %s", backup)
            _fsync_directory(final_out_path.parent)
        except OSError:  # pragma: no cover - rollback is best-effort, logged
            logger.exception(
                "promotion rollback incomplete job_id=%s attempt=%d",
                claim.job_id,
                claim.attempt,
            )

    def _finalize_approval_reservation(
        self,
        job_type: str,
        job_id: str,
        claim: ExecutionClaim,
        result: Mapping[str, object],
    ) -> None:
        """Close the consumed approval's reservation after durable ``COMPLETED``.

        Idempotent and never fatal: the job is already terminal, so a skipped
        finalization is logged degradation while the reservation stays fenced
        by its ``last_attempt`` (startup reconciliation retries it).
        """
        approval_id = result.get("approval_id") if isinstance(result, Mapping) else None
        if not isinstance(approval_id, str) or not approval_id:
            return
        from nexus_ai_agent.nagar.creative.handoff import STORYBOARD_RENDER_JOB_TYPE

        if job_type != STORYBOARD_RENDER_JOB_TYPE:
            return
        from nexus_ai_agent.creative.storyboard_jobs import finalize_storyboard_approval

        error = finalize_storyboard_approval(approval_id, job_id=job_id, attempt=claim.attempt)
        if error is not None:
            logger.info(
                "approval finalization skipped job_id=%s attempt=%d reason=%s",
                job_id,
                claim.attempt,
                error,
            )

    def _reconcile_completed_approval_reservations(self) -> int:
        """Idempotent startup reconciliation of approval reservations.

        A process can die between the durable ``COMPLETED`` commit and the
        approval finalization; on startup every completed job whose result
        carries an approval id gets its reservation finalized again (a no-op
        when it already is). A superseded attempt's reservation is skipped:
        it is owned by a different ``last_attempt``.
        """
        from nexus_ai_agent.nagar.creative.handoff import STORYBOARD_RENDER_JOB_TYPE

        with self._db_lock, self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, attempt, result_json FROM nexus_job_queue
                WHERE status = ? AND job_type = ?
                """,
                (JobStatus.COMPLETED.value, STORYBOARD_RENDER_JOB_TYPE),
            ).fetchall()
        from nexus_ai_agent.creative.storyboard_jobs import finalize_storyboard_approval

        finalized = 0
        for row in rows:
            try:
                parsed = json.loads(str(row["result_json"] or ""))
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            approval_id = parsed.get("approval_id")
            attempt = row["attempt"]
            if not isinstance(approval_id, str) or not approval_id:
                continue
            if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
                continue
            if (
                finalize_storyboard_approval(approval_id, job_id=str(row["id"]), attempt=attempt)
                is None
            ):
                finalized += 1
        return finalized

    async def _confirm_safely(
        self,
        publication: ArtifactPublication,
        payload: dict[str, object],
        result: dict[str, object],
        claim: ExecutionClaim,
    ) -> str | None:
        """Commit the attempt's mandatory durable side effect, fail-closed.

        Runs after verification + publication and BEFORE the ``COMPLETED``
        commit, so a job can never become terminal-success without its
        confirmation (the artifact→revision binding).  Returns ``None`` on
        success or a typed failure reason on refusal; any exception is a
        refusal, never an unconfirmed success.  The queue-minted execution
        identity is injected so the callback can scope the commit to this
        exact attempt.
        """
        assert publication.confirm is not None
        confirm_context = dict(result)
        confirm_context["_queue_job_id"] = claim.job_id
        confirm_context["_queue_attempt"] = claim.attempt
        confirm_context["_queue_attempt_id"] = creative_attempt_id(claim.job_id, claim.attempt)
        confirm_context["_queue_fence_check"] = lambda: self._owns_execution(
            claim, JobStatus.VERIFYING
        )
        try:
            await publication.confirm(payload, confirm_context)
        except Exception as exc:  # noqa: BLE001 - an unconfirmed success must fail closed
            logger.warning(
                "artifact publication confirm failed; failing the job closed", exc_info=True
            )
            code = getattr(exc, "code", None)
            return str(code) if isinstance(code, str) and code else "confirmation_failed"
        return None

    async def _retract_confirmation_safely(
        self,
        publication: ArtifactPublication,
        payload: dict[str, object],
        result: dict[str, object],
        claim: ExecutionClaim,
    ) -> None:
        """Undo a committed confirmation after a lost terminal CAS (best effort).

        A takeover can land *inside* the confirm window: the attempt commits its
        durable side effect (the artifact→revision binding) and then loses the
        ``COMPLETED`` CAS.  The committed row must not survive a non-terminal
        attempt, so the publication's ``retract_confirmation`` is called with the
        queue-minted identity; the implementation scopes the removal to exactly
        the row this attempt wrote (fencing token), never a successor's.  A
        failure here is logged, never fatal: the row is already non-terminal and
        recoverable, and the next attempt re-runs the confirmation idempotently.
        """
        if publication.retract_confirmation is None:
            return
        retract_context = dict(result)
        retract_context["_queue_job_id"] = claim.job_id
        retract_context["_queue_attempt"] = claim.attempt
        try:
            await publication.retract_confirmation(payload, retract_context)
        except Exception:  # noqa: BLE001 - a failed retraction must not mask the refusal
            logger.warning(
                "artifact publication confirmation retraction failed; "
                "the binding is scoped to a non-terminal attempt",
                exc_info=True,
            )

    async def _verify_safely(
        self,
        verifier: ArtifactVerifier,
        payload: dict[str, object],
        result: dict[str, object],
    ) -> VerificationOutcome:
        """Run the verifier fail-closed: a crashing verifier fails the job.

        The verifier only reads the world (file bytes, probe); it never
        writes, so re-running verification after recovery is idempotent.
        """
        try:
            return await asyncio.to_thread(verifier, payload, result)
        except Exception as exc:  # noqa: BLE001 - fail-closed by contract
            logger.warning(
                "artifact verifier crashed; failing the job closed: %s", exc, exc_info=True
            )
            return VerificationOutcome(
                ok=False,
                reason_code="verifier_crashed",
                summary={"status": "failed", "reason_code": "verifier_crashed"},
            )

    async def _notify_completion(self, completion: JobCompletion) -> None:
        """Fan a terminal job state out to the injected hook (D4).

        Strictly fail-safe: the durable state is already persisted before
        this runs, so a broken notifier must never corrupt the queue or
        lose a job result.
        """
        if self._on_job_finished is None:
            return
        try:
            await self._on_job_finished(completion)
        except Exception:  # noqa: BLE001 - notifier must never break the queue
            logger.warning(
                "job completion notifier failed for job %s",
                completion.job_id,
                exc_info=True,
            )

    def _initialize_db(self) -> None:
        """Create/migrate only queue-owned tables and backfill derivable identities."""
        with self._connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS nexus_job_queue (
                    id TEXT PRIMARY KEY,
                    job_type TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT
                )
                """
            )
            columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(nexus_job_queue)")
            }
            additions = {
                "attempt": "INTEGER NOT NULL DEFAULT 0",
                "request_id": "TEXT",
                "request_fingerprint": "TEXT",
                "transaction_id": "TEXT",
                "artifact_passport_json": "TEXT",
                "attempt_history_json": "TEXT NOT NULL DEFAULT '[]'",
                # Liveness is never derived from started_at or migration time.
                "heartbeat_at": "TEXT",
                # Phase 4: UNKNOWN outcome marker (null=clean, 'unknown'=blocked,
                # 'reconciled:<outcome>'=resolved with evidence)
                "unknown_outcome": "TEXT",
            }
            for name, declaration in additions.items():
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE nexus_job_queue ADD COLUMN {name} {declaration}"
                    )
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_nexus_job_queue_request_id "
                "ON nexus_job_queue(request_id)"
            )
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_nexus_job_queue_transaction_id "
                "ON nexus_job_queue(transaction_id)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS nexus_attempt_leases (
                    job_id TEXT NOT NULL,
                    attempt_id TEXT NOT NULL,
                    attempt_epoch INTEGER NOT NULL CHECK(attempt_epoch >= 1),
                    worker_id TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(
                        status IN (
                            'RUNNING',
                            'VERIFYING',
                            'COMPLETED',
                            'FAILED',
                            'SUPERSEDED',
                            'CANCELLED'
                        )
                    ),
                    heartbeat_at_s REAL,
                    lease_ttl_s REAL NOT NULL CHECK(lease_ttl_s > 0.0),
                    started_at TEXT NOT NULL CHECK(length(trim(started_at)) > 0),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (job_id, attempt_epoch)
                )
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_nexus_attempt_leases_single_active
                ON nexus_attempt_leases(job_id)
                WHERE status IN ('RUNNING', 'VERIFYING')
                """
            )
            ensure_outbox_schema(connection)
            self._backfill_request_identities(connection)
            self._backfill_legacy_attempts(connection)

    def _backfill_request_identities(self, connection: sqlite3.Connection) -> None:
        """Fill stable identities for queue rows written by the previous schema."""
        rows = connection.execute(
            """
            SELECT id, job_type, idempotency_key, payload_json,
                   request_id, request_fingerprint, transaction_id
            FROM nexus_job_queue
            WHERE request_id IS NULL OR request_fingerprint IS NULL OR transaction_id IS NULL
            ORDER BY created_at, id
            """
        ).fetchall()
        for row in rows:
            job_id = str(row["id"])
            try:
                payload = json.loads(str(row["payload_json"]))
                if not isinstance(payload, dict):
                    raise ValueError("payload is not an object")
                identity = build_request_identity(
                    str(row["job_type"]), str(row["idempotency_key"]), payload
                )
            except Exception as exc:  # noqa: BLE001 - corrupt legacy rows remain unknown
                logger.warning(
                    "request_identity_backfill_skipped job_id=%s reason=%s",
                    job_id,
                    type(exc).__name__,
                )
                continue
            expected = (
                identity.request_id,
                identity.request_fingerprint,
                identity.transaction_id,
            )
            existing = tuple(
                str(row[column]) if row[column] is not None else None
                for column in ("request_id", "request_fingerprint", "transaction_id")
            )
            if any(
                value is not None and value != expected[index]
                for index, value in enumerate(existing)
            ):
                raise RuntimeError(f"persisted request identity does not match job {job_id}")
            if all(value is not None for value in existing):
                continue
            connection.execute(
                """
                UPDATE nexus_job_queue
                SET request_id = ?, request_fingerprint = ?, transaction_id = ?
                WHERE id = ?
                  AND (request_id IS NULL OR request_fingerprint IS NULL OR transaction_id IS NULL)
                """,
                (*expected, job_id),
            )

    def _backfill_legacy_attempts(self, connection: sqlite3.Connection) -> None:
        """Record missing latest legacy attempts without inventing older history."""
        select_missing = """
            SELECT q.id, q.attempt, q.status, q.started_at, q.finished_at, q.error,
                   q.result_json, q.artifact_passport_json, q.attempt_history_json
            FROM nexus_job_queue AS q
            WHERE q.attempt > 0
              AND (
                json_valid(q.attempt_history_json) = 0
                OR json_type(
                    CASE WHEN json_valid(q.attempt_history_json)
                         THEN q.attempt_history_json ELSE 'null' END
                ) != 'array'
                OR NOT EXISTS (
                    SELECT 1
                    FROM json_each(
                        CASE
                            WHEN json_valid(q.attempt_history_json)
                             AND json_type(q.attempt_history_json) = 'array'
                            THEN q.attempt_history_json ELSE '[]'
                        END
                    ) AS prior
                    WHERE prior.type = 'object'
                      AND json_type(
                          CASE WHEN prior.type = 'object' THEN prior.value ELSE '{}' END,
                          '$.attempt'
                      ) = 'integer'
                      AND json_extract(
                          CASE WHEN prior.type = 'object' THEN prior.value ELSE '{}' END,
                          '$.attempt'
                      ) = q.attempt
                )
              )
            ORDER BY q.created_at, q.id
        """
        try:
            rows = connection.execute(select_missing).fetchall()
        except sqlite3.OperationalError as exc:
            if not any(name in str(exc) for name in ("json_valid", "json_type", "json_each")):
                raise
            # JSON1 is bundled with supported SQLite builds, but retain a
            # portable Python filter for builds compiled without the extension.
            logger.info("sqlite_json1_unavailable; scanning attempt histories in Python")
            rows = connection.execute(
                """
                SELECT id, attempt, status, started_at, finished_at, error, result_json,
                       artifact_passport_json, attempt_history_json
                FROM nexus_job_queue WHERE attempt > 0 ORDER BY created_at, id
                """
            ).fetchall()

        for row in rows:
            job_id = str(row["id"])
            attempt_number = int(row["attempt"])
            try:
                history = self._decode_attempt_history(str(row["attempt_history_json"] or "[]"))
                if any(self._attempt_number(entry) == attempt_number for entry in history):
                    continue
            except CreativePassportError as exc:
                # A malformed queue-owned history is evidence degradation,
                # not a reason to prevent the entire queue from starting.
                logger.warning(
                    "legacy_attempt_history_backfill_skipped job_id=%s reason=%s",
                    job_id,
                    type(exc).__name__,
                )
                continue

            persisted_status = str(row["status"])
            if persisted_status == JobStatus.COMPLETED.value:
                attempt_status = "legacy_observed_completed"
            elif persisted_status in {
                JobStatus.FAILED_RETRYABLE.value,
                JobStatus.FAILED_TERMINAL.value,
            }:
                attempt_status = "legacy_observed_failed"
            else:
                attempt_status = "interrupted"
            result_json = str(row["result_json"]) if row["result_json"] is not None else None
            verification_json: str | None = None
            if result_json is not None:
                try:
                    legacy_result = json.loads(result_json)
                    verification = (
                        legacy_result.get(VERIFICATION_RESULT_KEY)
                        if isinstance(legacy_result, dict)
                        else None
                    )
                    if isinstance(verification, dict):
                        verification_json = canonical_json(verification)
                except (TypeError, ValueError):
                    verification_json = None
            history.append(
                {
                    "attempt": attempt_number,
                    "attempt_id": creative_attempt_id(job_id, attempt_number),
                    "status": attempt_status,
                    "started_at": str(row["started_at"]) if row["started_at"] is not None else None,
                    "verifying_at": None,
                    "verified_at": None,
                    "finished_at": str(row["finished_at"])
                    if row["finished_at"] is not None
                    else None,
                    "error": str(row["error"]) if row["error"] is not None else None,
                    "execution_result_json": result_json,
                    "verification_json": verification_json,
                    "execution_evidence_json": None,
                    "passport_json": str(row["artifact_passport_json"])
                    if row["artifact_passport_json"] is not None
                    else None,
                    "reconciled_from_attempt_id": None,
                }
            )
            connection.execute(
                "UPDATE nexus_job_queue SET attempt_history_json = ? WHERE id = ?",
                (canonical_json(history), job_id),
            )

    def _insert_or_get(
        self,
        job_type: str,
        idempotency_key: str,
        payload: dict[str, object],
        payload_json: str | None = None,
    ) -> _EnqueueOutcome:
        """Insert the frozen request or describe the existing row exactly."""
        if payload_json is None:
            payload_json = canonical_json(payload)
        try:
            persisted_payload = json.loads(payload_json)
        except (TypeError, ValueError) as exc:
            raise CreativePassportError("queue payload is not valid canonical JSON") from exc
        if not isinstance(persisted_payload, dict):
            raise CreativePassportError("queue payload must serialize to a JSON object")
        snapshot = {str(key): value for key, value in persisted_payload.items()}
        identity = build_request_identity(job_type, idempotency_key, snapshot)
        payload_digest = digest_of(snapshot)
        proposed_job_id = uuid4().hex

        with self._db_lock, self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO nexus_job_queue
                    (id, job_type, idempotency_key, payload_json, status, created_at,
                     request_id, request_fingerprint, transaction_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO NOTHING
                """,
                (
                    proposed_job_id,
                    job_type,
                    idempotency_key,
                    payload_json,
                    JobStatus.PENDING.value,
                    _now(),
                    identity.request_id,
                    identity.request_fingerprint,
                    identity.transaction_id,
                ),
            )
            if cursor.rowcount == 1:
                return _EnqueueOutcome(
                    job_id=proposed_job_id,
                    created=True,
                    payload_conflict=False,
                    payload_digest=payload_digest,
                    status=JobStatus.PENDING.value,
                    status_known=True,
                )

            existing = connection.execute(
                """
                SELECT id, job_type, idempotency_key, payload_json, status,
                       request_id, request_fingerprint, transaction_id
                FROM nexus_job_queue WHERE idempotency_key = ?
                """,
                (idempotency_key,),
            ).fetchone()
            if existing is None:
                raise RuntimeError("idempotency conflict occurred without an existing queue row")
            existing_id = str(existing["id"])
            existing_type = str(existing["job_type"])
            try:
                existing_payload = json.loads(str(existing["payload_json"]))
                if not isinstance(existing_payload, dict):
                    raise ValueError("persisted queue payload is not an object")
                existing_payload = {str(key): value for key, value in existing_payload.items()}
                existing_identity = build_request_identity(
                    existing_type, str(existing["idempotency_key"]), existing_payload
                )
            except Exception as exc:  # noqa: BLE001 - corrupt durable request fails closed
                raise RuntimeError(
                    f"existing request identity is corrupt for job {existing_id}"
                ) from exc
            persisted_identity = (
                str(existing["request_id"]),
                str(existing["request_fingerprint"]),
                str(existing["transaction_id"]),
            )
            computed_identity = (
                existing_identity.request_id,
                existing_identity.request_fingerprint,
                existing_identity.transaction_id,
            )
            if persisted_identity != computed_identity:
                raise RuntimeError(f"existing request identity is corrupt for job {existing_id}")

            same_request = (
                existing_type == job_type
                and existing_identity.request_fingerprint == identity.request_fingerprint
            )
            conflict = not same_request
            rejected = conflict and (
                job_type == CREATIVE_RENDER_JOB_TYPE or existing_type == CREATIVE_RENDER_JOB_TYPE
            )
            if conflict and rejected:
                logger.warning(
                    "creative_request_idempotency_conflict: key=%s existing_job=%s; "
                    "changed creative request rejected",
                    idempotency_key,
                    existing_id,
                )
            elif conflict:
                logger.warning(
                    "job_idempotency_payload_conflict: key=%s existing_job=%s "
                    "original payload wins",
                    idempotency_key,
                    existing_id,
                )

            raw_status = str(existing["status"])
            try:
                status = parse_job_status(raw_status).value
                status_known = True
            except ValueError:
                status = raw_status
                status_known = False
            return _EnqueueOutcome(
                job_id=existing_id,
                created=False,
                payload_conflict=conflict,
                payload_digest=payload_digest,
                status=status,
                status_known=status_known,
                rejected=rejected,
            )

    def _fetch_row(self, job_id: str) -> sqlite3.Row | None:
        with self._db_lock, self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM nexus_job_queue WHERE id = ?", (job_id,)
            ).fetchone()
            return cast(sqlite3.Row | None, row)

    def _fetch_row_full(self, job_id: str) -> sqlite3.Row | None:
        with self._db_lock, self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM nexus_job_queue WHERE id = ?", (job_id,)
            ).fetchone()
            return cast(sqlite3.Row | None, row)

    def _decode_attempt_history(self, raw: str) -> list[dict[str, object]]:
        """Decode the queue-owned, row-atomic attempt ledger."""
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CreativePassportError("persisted attempt history is malformed") from exc
        if not isinstance(parsed, list) or any(not isinstance(item, dict) for item in parsed):
            raise CreativePassportError("persisted attempt history is not a list of records")
        return [{str(key): value for key, value in item.items()} for item in parsed]

    @staticmethod
    def _attempt_number(record: Mapping[str, object]) -> int:
        """Read a persisted attempt number without trusting arbitrary JSON types."""
        value = record.get("attempt")
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise CreativePassportError("persisted attempt number is invalid")
        return value

    def _fetch_attempt_history(self, job_id: str) -> list[dict[str, object]] | None:
        with self._db_lock, self._connection() as connection:
            row = connection.execute(
                "SELECT attempt_history_json FROM nexus_job_queue WHERE id = ?", (job_id,)
            ).fetchone()
        if row is None:
            return None
        records = self._decode_attempt_history(str(row["attempt_history_json"] or "[]"))
        history: list[dict[str, object]] = []
        for record in records:
            result_json = record.get("execution_result_json")
            verification_json = record.get("verification_json")
            result = json.loads(result_json) if isinstance(result_json, str) else None
            verification = (
                json.loads(verification_json) if isinstance(verification_json, str) else None
            )
            history.append(
                {
                    "attempt_number": self._attempt_number(record),
                    "attempt_id": str(record["attempt_id"]),
                    "status": str(record["status"]),
                    "started_at": record.get("started_at"),
                    "verifying_at": record.get("verifying_at"),
                    "verified_at": record.get("verified_at"),
                    "finished_at": record.get("finished_at"),
                    "error": record.get("error"),
                    "result": result,
                    "verification": verification,
                    "reconciled_from_attempt_id": record.get("reconciled_from_attempt_id"),
                }
            )
        return history

    def _fetch_passport_context(
        self, job_id: str
    ) -> tuple[dict[str, object], dict[str, object], str] | None:
        with self._db_lock, self._connection() as connection:
            queue_row = connection.execute(
                "SELECT * FROM nexus_job_queue WHERE id = ?", (job_id,)
            ).fetchone()
            if queue_row is None:
                return None
            stored_passport = queue_row["artifact_passport_json"]
            if stored_passport is None:
                raise LookupError(f"job {job_id} has no persisted artifact passport")
            try:
                passport_obj = json.loads(str(stored_passport))
                passport_attempt_id = str(passport_obj["attempt"]["attempt_id"])
            except (TypeError, KeyError, json.JSONDecodeError) as exc:
                raise CreativePassportError("persisted queue passport is malformed") from exc
            history = self._decode_attempt_history(str(queue_row["attempt_history_json"] or "[]"))
            attempt_record = next(
                (item for item in history if item.get("attempt_id") == passport_attempt_id),
                None,
            )
            if attempt_record is None:
                raise CreativePassportError("passport's producing attempt is missing")
        return dict(queue_row), attempt_record, str(stored_passport)

    def _find_verified_attempt(self, job_id: str, before_attempt: int) -> dict[str, object] | None:
        """Find the newest earlier attempt with a durable verified passport."""
        with self._db_lock, self._connection() as connection:
            row = connection.execute(
                "SELECT attempt_history_json FROM nexus_job_queue WHERE id = ?", (job_id,)
            ).fetchone()
        if row is None:
            return None
        history = self._decode_attempt_history(str(row["attempt_history_json"] or "[]"))
        candidates = [
            entry
            for entry in history
            if self._attempt_number(entry) < before_attempt
            and entry.get("status") in {"verified", "completed"}
            and isinstance(entry.get("passport_json"), str)
        ]
        if not candidates:
            return None
        return max(candidates, key=self._attempt_number)

    def _reverify_candidate(
        self, job_record: dict[str, object], attempt_record: dict[str, object]
    ) -> tuple[dict[str, object], str, str]:
        """Rebuild a prior attempt's passport from persisted bytes before reuse."""
        verifier = self._artifact_verifiers.get(CREATIVE_RENDER_JOB_TYPE)
        stored_passport = attempt_record.get("passport_json")
        if verifier is None or not isinstance(stored_passport, str):
            raise CreativePassportError("verified attempt has no reusable passport/verifier")
        passport = reverify_stored_passport(
            artifact_root=self._artifact_root,
            job_record=job_record,
            attempt_record=attempt_record,
            stored_passport_json=stored_passport,
            verifier=verifier,
        )
        result_raw = attempt_record.get("execution_result_json")
        if not isinstance(result_raw, str):
            raise CreativePassportError("verified attempt has no persisted execution result")
        result = json.loads(result_raw)
        if not isinstance(result, dict):
            raise CreativePassportError("verified attempt result is malformed")
        result["artifact_passport_id"] = passport.passport_id
        return (
            {str(key): value for key, value in result.items()},
            stored_passport,
            str(attempt_record["attempt_id"]),
        )

    def _reset_unfinished(
        self,
        stale_after: timedelta | None,
        exclude: set[str],
        only: set[str] | None = None,
    ) -> list[tuple[str, str, int | None]]:
        """Reset orphaned rows and return only CAS-confirmed takeovers.

        A pending row is re-listed as ``(job_id, job_type, None)``; it was
        never owned and is not a takeover. In-flight rows carry their previous
        attempt only when the status-and-attempt CAS actually commits, so a
        racing reservation cannot be misreported as superseded.

        ``only`` restricts the sweep to a specific set of job ids (the
        job-scoped recovery primitive); ``None`` sweeps the whole sidecar.
        """
        in_flight = (JobStatus.PROCESSING.value, JobStatus.VERIFYING.value)
        now = _utc_now()
        cutoff: datetime | None = None
        if stale_after is not None:
            if stale_after < timedelta(0):
                raise ValueError("stale_after must not be negative")
            try:
                cutoff = now - stale_after
            except OverflowError:
                return []  # an unrepresentable window proves nothing
        with self._db_lock, self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, job_type, status, started_at, heartbeat_at, attempt, attempt_history_json
                FROM nexus_job_queue
                WHERE status IN (?, ?, ?)
                ORDER BY created_at, id
                """,
                (JobStatus.PENDING.value, *in_flight),
            ).fetchall()
            selected: list[tuple[str, str, int | None]] = []
            for row in rows:
                job_id = str(row["id"])
                job_type = str(row["job_type"])
                if job_id in exclude:
                    continue
                if only is not None and job_id not in only:
                    continue  # job-scoped sweep: never touch unrelated rows
                if str(row["status"]) in in_flight:
                    heartbeat_raw = row["heartbeat_at"]
                    heartbeat = _parse_heartbeat(heartbeat_raw, now)
                    if heartbeat is None:
                        continue  # UNKNOWN is neither proof of life nor death
                    if cutoff is not None and heartbeat >= cutoff:
                        continue  # strict boundary: equality is not stale
                    raw_attempt = row["attempt"]
                    if not isinstance(raw_attempt, int) or isinstance(raw_attempt, bool):
                        continue
                    current_attempt = raw_attempt
                    if current_attempt < 1:
                        continue  # no minted fencing token: no automatic takeover
                    raw_history = row["attempt_history_json"]
                    try:
                        history = self._decode_attempt_history(str(raw_history or "[]"))
                        for entry in history:
                            if self._attempt_number(entry) == current_attempt and entry.get(
                                "status"
                            ) in {"processing", "verifying"}:
                                entry["status"] = "interrupted"
                                entry["finished_at"] = _now()
                                entry["error"] = entry.get("error") or (
                                    "process_recovered_before_attempt_checkpoint"
                                )
                        history_json = canonical_json(history)
                    except CreativePassportError as exc:
                        # The queue row remains the state authority, but its
                        # corrupt attempt evidence cannot be reconstructed.
                        # Preserve the raw bytes, release the orphaned in-flight
                        # state, and let other rows recover independently.
                        logger.warning(
                            "attempt_history_unreadable_during_recovery "
                            "job_id=%s attempt=%s reason=%s; preserving raw history",
                            job_id,
                            current_attempt,
                            type(exc).__name__,
                        )
                        history_json = raw_history
                    cursor = connection.execute(
                        """
                        UPDATE nexus_job_queue
                        SET status = ?, started_at = NULL, heartbeat_at = NULL,
                            attempt_history_json = ?
                        WHERE id = ? AND status IN (?, ?) AND attempt = ?
                          AND heartbeat_at = ?
                        """,
                        (
                            JobStatus.PENDING.value,
                            history_json,
                            job_id,
                            *in_flight,
                            current_attempt,
                            heartbeat_raw,
                        ),
                    )
                    if cursor.rowcount != 1:
                        continue
                    connection.execute(
                        """
                        UPDATE nexus_attempt_leases
                        SET status = 'SUPERSEDED', updated_at = ?
                        WHERE job_id = ? AND attempt_epoch = ?
                          AND status IN ('RUNNING', 'VERIFYING')
                        """,
                        (now.isoformat(), job_id, current_attempt),
                    )
                    selected.append((job_id, job_type, current_attempt or None))
                else:
                    selected.append((job_id, job_type, None))
        return selected

    def _select_pending(self) -> list[str]:
        """Return ids of rows still in ``pending``, oldest first."""
        with self._db_lock, self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id FROM nexus_job_queue
                WHERE status = ?
                ORDER BY created_at, id
                """,
                (JobStatus.PENDING.value,),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def job_ids(self) -> list[str]:
        """Every durable job id, oldest first (recovery/backfill iteration)."""
        with self._db_lock, self._connection() as connection:
            rows = connection.execute(
                "SELECT id FROM nexus_job_queue ORDER BY created_at, id"
            ).fetchall()
        return [str(row[0]) for row in rows]

    # ------------------------------------------------------------------
    # Fenced transitions.  Every method below is a compare-and-set on
    # (id, expected status[, attempt]) and returns whether it committed.
    # ``rowcount`` is the proof: 1 = this execution still owned the row.
    # ------------------------------------------------------------------
    def _mark_processing(self, job_id: str) -> ExecutionClaim | None:
        """Reservation: PENDING → PROCESSING, minting the fencing token.

        Source state is PENDING **only** — a PROCESSING/VERIFYING row is
        owned by a live execution and is never re-reserved (takeover goes
        through ``resume_pending`` explicitly).  Returns the claim (job id +
        the attempt value this reservation minted) or ``None`` if the CAS
        did not commit.
        """
        now_dt = _utc_now()
        now = now_dt.isoformat()
        now_epoch_s = now_dt.timestamp()
        with self._db_lock, self._write_connection() as connection:
            cursor = connection.execute(
                """
                UPDATE nexus_job_queue
                SET status = ?, started_at = ?, heartbeat_at = ?, attempt = attempt + 1
                WHERE id = ? AND status = ?
                """,
                (JobStatus.PROCESSING.value, now, now, job_id, JobStatus.PENDING.value),
            )
            if cursor.rowcount != 1:
                return None
            row = connection.execute(
                "SELECT attempt, attempt_history_json FROM nexus_job_queue WHERE id = ?",
                (job_id,),
            ).fetchone()
            attempt_number = int(row["attempt"])
            identifier = creative_attempt_id(job_id, attempt_number)
            history = self._decode_attempt_history(str(row["attempt_history_json"] or "[]"))
            history.append(
                {
                    "attempt": attempt_number,
                    "attempt_id": identifier,
                    "status": "processing",
                    "started_at": now,
                    "verifying_at": None,
                    "verified_at": None,
                    "finished_at": None,
                    "error": None,
                    "execution_result_json": None,
                    "verification_json": None,
                    "execution_evidence_json": None,
                    "passport_json": None,
                    "reconciled_from_attempt_id": None,
                }
            )
            ledger_cursor = connection.execute(
                """
                UPDATE nexus_job_queue SET attempt_history_json = ?
                WHERE id = ? AND status = ? AND attempt = ?
                """,
                (
                    canonical_json(history),
                    job_id,
                    JobStatus.PROCESSING.value,
                    attempt_number,
                ),
            )
            if ledger_cursor.rowcount != 1:
                raise RuntimeError("reservation lost before its attempt ledger could be appended")
            connection.execute(
                """
                UPDATE nexus_attempt_leases
                SET status = 'SUPERSEDED', updated_at = ?
                WHERE job_id = ? AND attempt_epoch < ? AND status IN ('RUNNING', 'VERIFYING')
                """,
                (now, job_id, attempt_number),
            )
            connection.execute(
                """
                INSERT INTO nexus_attempt_leases (
                    job_id, attempt_id, attempt_epoch, worker_id, status,
                    heartbeat_at_s, lease_ttl_s, started_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?)
                """,
                (
                    job_id,
                    identifier,
                    attempt_number,
                    self._worker_id,
                    now_epoch_s,
                    self._lease_ttl_s,
                    now,
                    now,
                ),
            )
            q_meta = connection.execute(
                "SELECT job_type, payload_json FROM nexus_job_queue WHERE id = ?",
                (job_id,),
            ).fetchone()
            outbox_payload: dict[str, object] = {
                "job_type": str(q_meta["job_type"]) if q_meta is not None else "unknown",
                "worker_id": self._worker_id,
            }
            if q_meta is not None:
                try:
                    parsed_p = json.loads(str(q_meta["payload_json"]))
                    if isinstance(parsed_p, dict):
                        for k in ("project_id", "revision_id"):
                            if parsed_p.get(k) is not None:
                                outbox_payload[k] = str(parsed_p[k])
                except ValueError:
                    pass
            insert_outbox_event_tx(
                connection,
                event_type=OUTBOX_EVENT_ATTEMPT_RESERVED,
                job_id=job_id,
                attempt_id=identifier,
                attempt_epoch=attempt_number,
                payload=outbox_payload,
                created_at=now,
            )
            return ExecutionClaim(job_id=job_id, attempt=attempt_number)

    def _owns_execution(self, claim: ExecutionClaim, expected: JobStatus) -> bool:
        """Read-side fence: is the row still ours, in ``expected`` state?"""
        with self._db_lock, self._connection() as connection:
            row = connection.execute(
                "SELECT status, attempt FROM nexus_job_queue WHERE id = ?", (claim.job_id,)
            ).fetchone()
        return (
            row is not None
            and str(row["status"]) == expected.value
            and int(row["attempt"]) == claim.attempt
        )

    def _mark_verifying(self, claim: ExecutionClaim) -> bool:
        """PROCESSING → VERIFYING, atomically advancing the attempt ledger."""
        try:
            now_dt = _utc_now()
            now = now_dt.isoformat()
            now_epoch_s = now_dt.timestamp()
            with self._db_lock, self._write_connection() as connection:
                cursor = connection.execute(
                    """
                    UPDATE nexus_job_queue SET status = ?, heartbeat_at = ?
                    WHERE id = ? AND status = ? AND attempt = ?
                    """,
                    (
                        JobStatus.VERIFYING.value,
                        now,
                        claim.job_id,
                        JobStatus.PROCESSING.value,
                        claim.attempt,
                    ),
                )
                if cursor.rowcount != 1:
                    return False
                row = connection.execute(
                    "SELECT attempt_history_json FROM nexus_job_queue WHERE id = ?",
                    (claim.job_id,),
                ).fetchone()
                history = self._decode_attempt_history(str(row[0] or "[]"))
                attempt = next(
                    (
                        entry
                        for entry in history
                        if self._attempt_number(entry) == claim.attempt
                        and entry.get("status") == "processing"
                    ),
                    None,
                )
                if attempt is None:
                    raise _AttemptTransitionError("missing processing attempt ledger record")
                attempt["status"] = "verifying"
                attempt["verifying_at"] = now
                ledger_cursor = connection.execute(
                    """
                    UPDATE nexus_job_queue SET attempt_history_json = ?
                    WHERE id = ? AND status = ? AND attempt = ?
                    """,
                    (
                        canonical_json(history),
                        claim.job_id,
                        JobStatus.VERIFYING.value,
                        claim.attempt,
                    ),
                )
                if ledger_cursor.rowcount != 1:
                    raise _AttemptTransitionError("attempt history transition lost its fence")
                connection.execute(
                    """
                    UPDATE nexus_attempt_leases
                    SET status = 'VERIFYING', heartbeat_at_s = ?, updated_at = ?
                    WHERE job_id = ? AND attempt_epoch = ? AND status = 'RUNNING'
                    """,
                    (now_epoch_s, now, claim.job_id, claim.attempt),
                )
                return True
        except _AttemptTransitionError:
            return False

    def _mark_pending(self, claim: ExecutionClaim) -> bool:
        """PROCESSING/VERIFYING → PENDING for OUR execution only (fenced CAS)."""
        try:
            with self._db_lock, self._connection() as connection:
                row = connection.execute(
                    """
                    SELECT attempt_history_json FROM nexus_job_queue
                    WHERE id = ? AND status IN (?, ?) AND attempt = ?
                    """,
                    (
                        claim.job_id,
                        JobStatus.PROCESSING.value,
                        JobStatus.VERIFYING.value,
                        claim.attempt,
                    ),
                ).fetchone()
                if row is None:
                    return False
                now = _now()
                history = self._decode_attempt_history(str(row["attempt_history_json"] or "[]"))
                attempt = next(
                    (entry for entry in history if self._attempt_number(entry) == claim.attempt),
                    None,
                )
                if attempt is None:
                    raise _AttemptTransitionError("missing live attempt ledger record")
                if attempt.get("status") in {"processing", "verifying"}:
                    attempt["status"] = "interrupted"
                    attempt["finished_at"] = now
                    attempt["error"] = attempt.get("error") or "worker_cancelled"
                elif attempt.get("status") != "verified":
                    raise _AttemptTransitionError("attempt is not recoverable")
                cursor = connection.execute(
                    """
                    UPDATE nexus_job_queue
                    SET status = ?, started_at = NULL, heartbeat_at = NULL,
                        attempt_history_json = ?
                    WHERE id = ? AND status IN (?, ?) AND attempt = ?
                    """,
                    (
                        JobStatus.PENDING.value,
                        canonical_json(history),
                        claim.job_id,
                        JobStatus.PROCESSING.value,
                        JobStatus.VERIFYING.value,
                        claim.attempt,
                    ),
                )
                if cursor.rowcount != 1:
                    return False
                connection.execute(
                    """
                    UPDATE nexus_attempt_leases
                    SET status = 'CANCELLED', updated_at = ?
                    WHERE job_id = ? AND attempt_epoch = ? AND status IN ('RUNNING', 'VERIFYING')
                    """,
                    (now, claim.job_id, claim.attempt),
                )
                return True
        except _AttemptTransitionError:
            return False

    def _record_verified_attempt(
        self,
        claim: ExecutionClaim,
        result: dict[str, object],
        verification: dict[str, object],
        execution_evidence: dict[str, object],
        stored_passport: str,
    ) -> bool:
        """Durably checkpoint verified trim bytes before terminal job completion."""
        result_json = canonical_json(result)
        verification_json = canonical_json(verification)
        execution_evidence_json = canonical_json(execution_evidence)
        with self._db_lock, self._write_connection() as connection:
            row = connection.execute(
                """
                SELECT attempt_history_json FROM nexus_job_queue
                WHERE id = ? AND status = ? AND attempt = ?
                """,
                (claim.job_id, JobStatus.VERIFYING.value, claim.attempt),
            ).fetchone()
            if row is None:
                return False
            history = self._decode_attempt_history(str(row["attempt_history_json"] or "[]"))
            attempt = next(
                (
                    entry
                    for entry in history
                    if self._attempt_number(entry) == claim.attempt
                    and entry.get("status") == "verifying"
                ),
                None,
            )
            if attempt is None:
                return False
            now = _now()
            attempt.update(
                {
                    "status": "verified",
                    "verified_at": now,
                    "execution_result_json": result_json,
                    "verification_json": verification_json,
                    "execution_evidence_json": execution_evidence_json,
                    "passport_json": stored_passport,
                }
            )
            cursor = connection.execute(
                """
                UPDATE nexus_job_queue
                SET attempt_history_json = ?, artifact_passport_json = ?
                WHERE id = ? AND status = ? AND attempt = ?
                """,
                (
                    canonical_json(history),
                    stored_passport,
                    claim.job_id,
                    JobStatus.VERIFYING.value,
                    claim.attempt,
                ),
            )
            if cursor.rowcount != 1:
                return False
            ver_digest = "sha256:" + hashlib.sha256(verification_json.encode("utf-8")).hexdigest()
            verified_payload: dict[str, object] = {
                "verification_proof_digest": ver_digest,
                "evidence_digest": ver_digest,
            }
            if isinstance(result.get("sha256"), str):
                verified_payload["artifact_digest"] = str(result["sha256"])
            if isinstance(result.get("artifact_path"), str):
                verified_payload["artifact_path"] = str(result["artifact_path"])
            insert_outbox_event_tx(
                connection,
                event_type=OUTBOX_EVENT_ATTEMPT_VERIFIED,
                job_id=claim.job_id,
                attempt_id=creative_attempt_id(claim.job_id, claim.attempt),
                attempt_epoch=claim.attempt,
                payload=verified_payload,
                created_at=now,
            )
            return True

    def _mark_completed(
        self,
        claim: ExecutionClaim,
        result: dict[str, object],
        stored_passport: str | None = None,
        attempt_status: str = "completed",
        reconciled_from_attempt_id: str | None = None,
    ) -> bool:
        """Persist the queue result and its matching attempt state atomically."""
        if attempt_status not in {"completed", "reconciled"}:
            raise ValueError("completion attempt status must be completed or reconciled")
        if attempt_status == "reconciled" and (
            stored_passport is None or reconciled_from_attempt_id is None
        ):
            raise ValueError("reconciliation requires a persisted passport and source attempt")

        def _sync_completed_lease(conn: sqlite3.Connection) -> None:
            q_row = conn.execute(
                "SELECT job_type, payload_json FROM nexus_job_queue "
                "WHERE id = ? AND status = ? AND attempt = ?",
                (claim.job_id, JobStatus.COMPLETED.value, claim.attempt),
            ).fetchone()
            if q_row is None:
                return
            ts = _now()
            conn.execute(
                """
                UPDATE nexus_attempt_leases
                SET status = 'COMPLETED', updated_at = ?
                WHERE job_id = ? AND attempt_epoch = ? AND status IN ('RUNNING', 'VERIFYING')
                """,
                (ts, claim.job_id, claim.attempt),
            )
            completed_payload: dict[str, object] = {
                "job_type": str(q_row["job_type"]),
                "worker_id": self._worker_id,
            }
            try:
                parsed_p = json.loads(str(q_row["payload_json"]))
            except ValueError:
                parsed_p = {}
            binding = result.get("artifact_binding")
            binding_dict = binding if isinstance(binding, dict) else {}
            project_id = binding_dict.get("project_id") or (
                parsed_p.get("project_id") if isinstance(parsed_p, dict) else None
            )
            if isinstance(project_id, str) and project_id:
                completed_payload["project_id"] = project_id
            base_rev = binding_dict.get("revision_id") or (
                parsed_p.get("revision_id") if isinstance(parsed_p, dict) else None
            )
            if isinstance(base_rev, str) and base_rev:
                completed_payload["base_revision_id"] = base_rev
                completed_payload["accepted_revision_id"] = str(
                    result.get("accepted_revision_id") or base_rev
                )
            art_sha = (
                binding_dict.get("artifact_id")
                or result.get("sha256")
                or result.get("content_sha256")
            )
            if isinstance(art_sha, str) and art_sha:
                completed_payload["artifact_digest"] = art_sha
            if isinstance(result.get("artifact_path"), str):
                completed_payload["artifact_path"] = str(result["artifact_path"])
            out_ver = result.get("asset_version_id") or binding_dict.get("artifact_version_id")
            if isinstance(out_ver, str) and out_ver:
                completed_payload["output_asset_version_id"] = out_ver
            in_vers = result.get("input_asset_version_ids") or (
                parsed_p.get("input_asset_version_ids") if isinstance(parsed_p, dict) else None
            )
            if isinstance(in_vers, (list, tuple)) and in_vers:
                completed_payload["input_asset_version_ids"] = [str(v) for v in in_vers]
            ver_block = result.get(VERIFICATION_RESULT_KEY)
            if isinstance(ver_block, dict):
                completed_payload["verification_proof_digest"] = (
                    "sha256:"
                    + hashlib.sha256(canonical_json(ver_block).encode("utf-8")).hexdigest()
                )
            insert_outbox_event_tx(
                conn,
                event_type=OUTBOX_EVENT_JOB_COMPLETED,
                job_id=claim.job_id,
                attempt_id=creative_attempt_id(claim.job_id, claim.attempt),
                attempt_epoch=claim.attempt,
                payload=completed_payload,
                created_at=ts,
            )

        self._tx_hook_local.hook = _sync_completed_lease
        result_json = canonical_json(result)
        with self._db_lock, self._connection() as connection:
            row = connection.execute(
                """
                SELECT attempt_history_json FROM nexus_job_queue
                WHERE id = ? AND status IN (?, ?) AND attempt = ?
                """,
                (
                    claim.job_id,
                    JobStatus.PROCESSING.value,
                    JobStatus.VERIFYING.value,
                    claim.attempt,
                ),
            ).fetchone()
            if row is None:
                return False
            history = self._decode_attempt_history(str(row["attempt_history_json"] or "[]"))
            attempt = next(
                (
                    entry
                    for entry in history
                    if self._attempt_number(entry) == claim.attempt
                    and entry.get("status") in {"processing", "verifying", "verified"}
                ),
                None,
            )
            if attempt is None:
                return False
            now = _now()
            attempt["status"] = attempt_status
            attempt["finished_at"] = now
            attempt["error"] = None
            if attempt_status == "reconciled":
                attempt["reconciled_from_attempt_id"] = reconciled_from_attempt_id
            else:
                attempt["execution_result_json"] = result_json
                if stored_passport is not None:
                    attempt["passport_json"] = stored_passport
            cursor = connection.execute(
                """
                UPDATE nexus_job_queue
                SET status = ?, result_json = ?, artifact_passport_json = ?,
                    attempt_history_json = ?, error = NULL, finished_at = ?
                WHERE id = ? AND status IN (?, ?) AND attempt = ?
                """,
                (
                    JobStatus.COMPLETED.value,
                    result_json,
                    stored_passport,
                    canonical_json(history),
                    now,
                    claim.job_id,
                    JobStatus.PROCESSING.value,
                    JobStatus.VERIFYING.value,
                    claim.attempt,
                ),
            )
            return cursor.rowcount == 1

    def _mark_failed(
        self,
        claim: ExecutionClaim,
        error: str,
        status: JobStatus = JobStatus.FAILED_TERMINAL,
        result: dict[str, object] | None = None,
    ) -> bool:
        """PROCESSING/VERIFYING → FAILED_* for OUR execution (fenced CAS).

        ``result`` is stored only for typed user failures (the durable
        ``{"success": False, "error_code": ...}`` dialect the notifier
        translates); execution crashes and verification refusals persist no
        result payload — the ``error`` text is the failure reason.
        """
        result_json = canonical_json(result) if result is not None else None
        with self._db_lock, self._connection() as connection:
            row = connection.execute(
                """
                SELECT attempt_history_json FROM nexus_job_queue
                WHERE id = ? AND status IN (?, ?) AND attempt = ?
                """,
                (
                    claim.job_id,
                    JobStatus.PROCESSING.value,
                    JobStatus.VERIFYING.value,
                    claim.attempt,
                ),
            ).fetchone()
            if row is None:
                return False
            history = self._decode_attempt_history(str(row["attempt_history_json"] or "[]"))
            attempt = next(
                (
                    entry
                    for entry in history
                    if self._attempt_number(entry) == claim.attempt
                    and entry.get("status") in {"processing", "verifying", "verified"}
                ),
                None,
            )
            if attempt is None:
                return False
            attempt["status"] = status.value
            now = _now()
            attempt["finished_at"] = now
            attempt["error"] = error
            if result_json is not None:
                attempt["execution_result_json"] = result_json
            cursor = connection.execute(
                """
                UPDATE nexus_job_queue
                SET status = ?, error = ?, result_json = ?,
                    attempt_history_json = ?, finished_at = ?
                WHERE id = ? AND status IN (?, ?) AND attempt = ?
                """,
                (
                    status.value,
                    error,
                    result_json,
                    canonical_json(history),
                    now,
                    claim.job_id,
                    JobStatus.PROCESSING.value,
                    JobStatus.VERIFYING.value,
                    claim.attempt,
                ),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                """
                UPDATE nexus_attempt_leases
                SET status = 'FAILED', updated_at = ?
                WHERE job_id = ? AND attempt_epoch = ? AND status IN ('RUNNING', 'VERIFYING')
                """,
                (now, claim.job_id, claim.attempt),
            )
            insert_outbox_event_tx(
                connection,
                event_type=OUTBOX_EVENT_JOB_FAILED,
                job_id=claim.job_id,
                attempt_id=creative_attempt_id(claim.job_id, claim.attempt),
                attempt_epoch=claim.attempt,
                payload={"error": error, "status": status.value},
                created_at=now,
            )
            return True

    def outbox_store(self) -> ProvenanceOutboxStore:
        """Return a :class:`ProvenanceOutboxStore` bound to this queue's SQLite DB."""
        if self._memory_connection is not None:
            return ProvenanceOutboxStore(memory_connection=self._memory_connection)
        return ProvenanceOutboxStore(self.db_path)

    @staticmethod
    def _lease_from_row(row: sqlite3.Row) -> AttemptLeaseRecord:
        hb_raw = row["heartbeat_at_s"]
        return AttemptLeaseRecord(
            job_id=str(row["job_id"]),
            attempt_id=str(row["attempt_id"]),
            attempt_epoch=int(row["attempt_epoch"]),
            worker_id=str(row["worker_id"]),
            status=str(row["status"]),
            heartbeat_at_s=float(hb_raw) if hb_raw is not None else None,
            lease_ttl_s=float(row["lease_ttl_s"]),
            started_at=str(row["started_at"]),
            updated_at=str(row["updated_at"]),
        )

    def get_attempt_lease(
        self, job_id: str, attempt_epoch: int | None = None
    ) -> AttemptLeaseRecord | None:
        """Return the latest (or specified epoch) attempt lease row for ``job_id``."""
        with self._db_lock, self._connection() as connection:
            if attempt_epoch is None:
                row = connection.execute(
                    """
                    SELECT * FROM nexus_attempt_leases
                    WHERE job_id = ?
                    ORDER BY attempt_epoch DESC
                    LIMIT 1
                    """,
                    (job_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT * FROM nexus_attempt_leases
                    WHERE job_id = ? AND attempt_epoch = ?
                    """,
                    (job_id, attempt_epoch),
                ).fetchone()
        return None if row is None else self._lease_from_row(row)

    def list_attempt_leases(self, job_id: str) -> list[AttemptLeaseRecord]:
        """Return all durable attempt lease rows for ``job_id``, oldest epoch first."""
        with self._db_lock, self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM nexus_attempt_leases
                WHERE job_id = ?
                ORDER BY attempt_epoch ASC
                """,
                (job_id,),
            ).fetchall()
        return [self._lease_from_row(row) for row in rows]

    def assert_attempt_owner(
        self,
        job_id: str,
        attempt_epoch: int,
        *,
        worker_id: str | None = None,
    ) -> AttemptLeaseRecord:
        """Fail closed with :class:`FencedAttemptCommitError` if attempt is superseded."""
        with self._db_lock, self._connection() as connection:
            q_row = connection.execute(
                "SELECT status, attempt FROM nexus_job_queue WHERE id = ?",
                (job_id,),
            ).fetchone()
            if q_row is None:
                raise FencedAttemptCommitError(f"job {job_id} does not exist")
            current_epoch = int(q_row["attempt"])
            if attempt_epoch < current_epoch:
                raise FencedAttemptCommitError(
                    f"stale attempt epoch {attempt_epoch} < current DB epoch "
                    f"{current_epoch} for {job_id}"
                )
            if attempt_epoch != current_epoch or str(q_row["status"]) not in (
                JobStatus.PROCESSING.value,
                JobStatus.VERIFYING.value,
            ):
                raise FencedAttemptCommitError(
                    f"attempt epoch {attempt_epoch} is not active owner of {job_id} "
                    f"(status={q_row['status']}, current_epoch={current_epoch})"
                )
            lease_row = connection.execute(
                """
                SELECT * FROM nexus_attempt_leases
                WHERE job_id = ? AND attempt_epoch = ?
                """,
                (job_id, attempt_epoch),
            ).fetchone()
            if lease_row is None:
                raise FencedAttemptCommitError(
                    f"no durable attempt lease found for {job_id} epoch={attempt_epoch}"
                )
            lease = self._lease_from_row(lease_row)
            if lease.status not in ("RUNNING", "VERIFYING"):
                raise FencedAttemptCommitError(
                    f"attempt lease status {lease.status} cannot commit for {job_id}"
                )
            if worker_id is not None and lease.worker_id != worker_id:
                raise FencedAttemptCommitError(
                    f"worker {worker_id!r} does not own {job_id} epoch={attempt_epoch} "
                    f"(owned by {lease.worker_id!r})"
                )
            return lease

    def takeover_stale_attempt(
        self,
        job_id: str,
        *,
        new_worker_id: str,
        now_epoch_s: float | None = None,
        lease_ttl_s: float | None = None,
    ) -> AttemptLeaseRecord:
        """Atomically supersede a stale RUNNING attempt under BEGIN IMMEDIATE.

        Takeover predicate (fail closed on every violation):
        1. Active attempt must exist and have status ``RUNNING``.
        2. Stored ``heartbeat_at_s`` and ``lease_ttl_s`` must be finite and ``> 0.0``.
        3. ``now_epoch_s`` must be finite, ``> 0.0``, and ``>= heartbeat_at_s`` (no rollback).
        4. ``now_epoch_s >= heartbeat_at_s + lease_ttl_s`` (fresh heartbeat refused).
        5. Monotonically mint ``new_attempt_epoch = attempt_epoch + 1`` and mark old ``SUPERSEDED``.
        """
        if not isinstance(new_worker_id, str) or not new_worker_id.strip():
            raise ValueError("new_worker_id must be a non-empty string")
        normalized_worker = new_worker_id.strip()
        effective_ttl = (
            self._lease_ttl_s
            if lease_ttl_s is None
            else _validate_finite_positive(lease_ttl_s, name="lease_ttl_s")
        )
        effective_now = (
            _utc_now().timestamp()
            if now_epoch_s is None
            else _validate_finite_positive(now_epoch_s, name="now_epoch_s")
        )
        now_iso = datetime.fromtimestamp(effective_now, tz=timezone.utc).isoformat()
        with self._db_lock, self._write_connection() as connection:
            lease_row = connection.execute(
                """
                SELECT * FROM nexus_attempt_leases
                WHERE job_id = ?
                ORDER BY attempt_epoch DESC
                LIMIT 1
                """,
                (job_id,),
            ).fetchone()
            if lease_row is None:
                raise StaleAttemptOwnershipError(f"no attempt lease exists for job {job_id}")
            current_status = str(lease_row["status"])
            if current_status != "RUNNING":
                raise StaleAttemptOwnershipError(
                    f"takeover refused for {job_id}: "
                    f"attempt status is {current_status}, not RUNNING"
                )
            hb_s = _validate_finite_positive(lease_row["heartbeat_at_s"], name="heartbeat_at_s")
            row_ttl_s = _validate_finite_positive(
                lease_row["lease_ttl_s"], name="stored lease_ttl_s"
            )
            if effective_now < hb_s:
                raise InvalidHeartbeatStateError(
                    f"clock rollback refused for {job_id}: "
                    f"now_epoch_s={effective_now} < heartbeat_at_s={hb_s}"
                )
            if effective_now < hb_s + row_ttl_s:
                raise StaleAttemptOwnershipError(
                    f"heartbeat is still fresh for {job_id}: "
                    f"now={effective_now} < deadline={hb_s + row_ttl_s}"
                )
            old_epoch = int(lease_row["attempt_epoch"])
            q_row = connection.execute(
                """
                SELECT status, attempt, attempt_history_json FROM nexus_job_queue
                WHERE id = ? AND status = ? AND attempt = ?
                """,
                (job_id, JobStatus.PROCESSING.value, old_epoch),
            ).fetchone()
            if q_row is None:
                raise StaleAttemptOwnershipError(
                    f"queue row for {job_id} epoch={old_epoch} is no longer PROCESSING"
                )
            superseded_cur = connection.execute(
                """
                UPDATE nexus_attempt_leases
                SET status = 'SUPERSEDED', updated_at = ?
                WHERE job_id = ? AND attempt_epoch = ? AND status = 'RUNNING'
                """,
                (now_iso, job_id, old_epoch),
            )
            if superseded_cur.rowcount != 1:
                raise StaleAttemptOwnershipError(
                    f"concurrent takeover superseded {job_id} epoch={old_epoch}"
                )
            new_epoch = old_epoch + 1
            new_attempt_id = creative_attempt_id(job_id, new_epoch)
            history = self._decode_attempt_history(str(q_row["attempt_history_json"] or "[]"))
            for entry in history:
                if self._attempt_number(entry) == old_epoch and entry.get("status") in {
                    "processing",
                    "verifying",
                }:
                    entry["status"] = "interrupted"
                    entry["finished_at"] = now_iso
                    entry["error"] = entry.get("error") or "lease_expired_takeover"
            history.append(
                {
                    "attempt": new_epoch,
                    "attempt_id": new_attempt_id,
                    "status": "processing",
                    "started_at": now_iso,
                    "verifying_at": None,
                    "verified_at": None,
                    "finished_at": None,
                    "error": None,
                    "execution_result_json": None,
                    "verification_json": None,
                    "execution_evidence_json": None,
                    "passport_json": None,
                    "reconciled_from_attempt_id": None,
                }
            )
            q_cur = connection.execute(
                """
                UPDATE nexus_job_queue
                SET attempt = ?, started_at = ?, heartbeat_at = ?, attempt_history_json = ?
                WHERE id = ? AND status = ? AND attempt = ?
                """,
                (
                    new_epoch,
                    now_iso,
                    now_iso,
                    canonical_json(history),
                    job_id,
                    JobStatus.PROCESSING.value,
                    old_epoch,
                ),
            )
            if q_cur.rowcount != 1:
                raise StaleAttemptOwnershipError(
                    f"queue CAS lost during takeover of {job_id} epoch={old_epoch}"
                )
            connection.execute(
                """
                INSERT INTO nexus_attempt_leases (
                    job_id, attempt_id, attempt_epoch, worker_id, status,
                    heartbeat_at_s, lease_ttl_s, started_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?)
                """,
                (
                    job_id,
                    new_attempt_id,
                    new_epoch,
                    normalized_worker,
                    effective_now,
                    effective_ttl,
                    now_iso,
                    now_iso,
                ),
            )
            insert_outbox_event_tx(
                connection,
                event_type=OUTBOX_EVENT_ATTEMPT_SUPERSEDED,
                job_id=job_id,
                attempt_id=str(lease_row["attempt_id"]),
                attempt_epoch=old_epoch,
                payload={"superseded_by": new_attempt_id, "new_worker_id": normalized_worker},
                created_at=now_iso,
            )
            insert_outbox_event_tx(
                connection,
                event_type=OUTBOX_EVENT_ATTEMPT_RESERVED,
                job_id=job_id,
                attempt_id=new_attempt_id,
                attempt_epoch=new_epoch,
                payload={"worker_id": normalized_worker, "supersedes_epoch": old_epoch},
                created_at=now_iso,
            )
            new_row = connection.execute(
                """
                SELECT * FROM nexus_attempt_leases
                WHERE job_id = ? AND attempt_epoch = ?
                """,
                (job_id, new_epoch),
            ).fetchone()
            assert new_row is not None
            return self._lease_from_row(new_row)

    def fenced_commit_completion(
        self,
        *,
        job_id: str,
        attempt_id: str,
        attempt_epoch: int,
        result: dict[str, object],
        stored_passport: str | None = None,
        worker_id: str | None = None,
    ) -> AttemptLeaseRecord:
        """Verify ownership and commit completion, raising FencedAttemptCommitError if stale."""
        lease = self.assert_attempt_owner(job_id, attempt_epoch, worker_id=worker_id)
        if lease.attempt_id != attempt_id:
            raise FencedAttemptCommitError(
                f"attempt_id mismatch for {job_id}: "
                f"expected {lease.attempt_id!r}, got {attempt_id!r}"
            )
        committed = self._mark_completed(
            ExecutionClaim(job_id=job_id, attempt=attempt_epoch),
            result,
            stored_passport=stored_passport,
        )
        if not committed:
            raise FencedAttemptCommitError(
                f"fenced completion CAS rejected for {job_id} epoch={attempt_epoch}"
            )
        updated = self.get_attempt_lease(job_id, attempt_epoch)
        assert updated is not None
        return updated

    def _fail_unclaimed(self, job_id: str, error: str, status: JobStatus) -> bool:
        """PENDING → FAILED_* (claim-time structural failure; unowned CAS).

        No token exists before a reservation; the CAS on ``status =
        pending`` is what proves nobody else reserved the row meanwhile.
        """
        with self._db_lock, self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE nexus_job_queue
                SET status = ?, error = ?, result_json = NULL, finished_at = ?
                WHERE id = ? AND status = ?
                """,
                (status.value, error, _now(), job_id, JobStatus.PENDING.value),
            )
            return cursor.rowcount == 1

    @staticmethod
    def _enable_durable_sqlite_sync(connection: sqlite3.Connection) -> None:
        """Require SQLite's strongest synchronous setting before queue I/O."""
        connection.execute("PRAGMA synchronous = EXTRA")
        row = connection.execute("PRAGMA synchronous").fetchone()
        if row is None or int(row[0]) != 3:
            raise RuntimeError("SQLite refused synchronous=EXTRA for the durable job queue")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        hook: Callable[[sqlite3.Connection], None] | None = getattr(
            self._tx_hook_local, "hook", None
        )
        self._tx_hook_local.hook = None
        if self._memory_connection is not None:
            try:
                self._enable_durable_sqlite_sync(self._memory_connection)
                yield self._memory_connection
                if hook is not None:
                    hook(self._memory_connection)
            except Exception:
                self._memory_connection.rollback()
                raise
            else:
                self._memory_connection.commit()
            return

        connection = sqlite3.connect(self._sqlite_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            self._enable_durable_sqlite_sync(connection)
            yield connection
            if hook is not None:
                hook(connection)
        except Exception:
            connection.rollback()
            raise
        else:
            connection.commit()
        finally:
            connection.close()

    @contextmanager
    def _write_connection(
        self, *, on_commit: Callable[[sqlite3.Connection], None] | None = None
    ) -> Iterator[sqlite3.Connection]:
        """Serialized write transaction using BEGIN IMMEDIATE on disk SQLite."""
        if self._memory_connection is not None:
            try:
                self._enable_durable_sqlite_sync(self._memory_connection)
                yield self._memory_connection
                if on_commit is not None:
                    on_commit(self._memory_connection)
            except Exception:
                self._memory_connection.rollback()
                raise
            else:
                self._memory_connection.commit()
            return

        connection = sqlite3.connect(self._sqlite_path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            self._enable_durable_sqlite_sync(connection)
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            if on_commit is not None:
                on_commit(connection)
        except Exception:
            connection.execute("ROLLBACK")
            raise
        else:
            connection.execute("COMMIT")
        finally:
            connection.close()


def _utc_now() -> datetime:
    """The single UTC clock used by reservations, heartbeats and recovery."""
    return datetime.now(timezone.utc)


def _now() -> str:
    return _utc_now().isoformat()


def _parse_heartbeat(value: object, now: datetime) -> datetime | None:
    """Return a trustworthy canonical UTC heartbeat, otherwise UNKNOWN.

    Only the queue's own serialization is accepted. Naive, non-UTC,
    noncanonical, corrupt and future values cannot prove liveness. Future
    values fail closed rather than becoming an immortal freshness claim.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if (
        parsed.tzinfo is None
        or parsed.utcoffset() != timedelta(0)
        or parsed.isoformat() != value
        or parsed > now
    ):
        return None
    return parsed
