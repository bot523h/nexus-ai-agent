"""The durable actor row is the single authority for the slice actor role.

These tests guard the Wave 9 actor-identity hardening: the role used for
authorization, the role written into the passport and the role written into a
revision decision must come from ``media_slice_actors``, never from the request
body and never from the ``X-Studio-Caller-Role`` header.  A caller that holds
only the shared dashboard credential must not be able to *claim* a role the
database does not grant it.  The header is gone from the engine's actor model
entirely (defect ID-1): the HTTP router derives the actor from the verified
principal and passes no role at all, so ``role=None`` — "the durable row
decides" — is the production path and a concrete ``role`` only models an
in-process caller that already knows what it expects.

Every test uses the real SQLite store and a real on-disk media file; there are
no mocks.  The two fault-injection seams (``before_seal`` and a monkeypatched
``_compute_request_sha256``) only *drive* a real state change, they never stand
in for the code under test.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import cast

import pytest
from real_media_fixtures import FRAME_RATE

from nexus_ai_agent.creative.real_media_vertical_slice import (
    portrait_scene_omega_executor as omega,
)
from nexus_ai_agent.creative.real_media_vertical_slice import (
    vertical_slice_orchestrator as orch_mod,
)

ActorNotAuthorizedError = orch_mod.ActorNotAuthorizedError
IdempotencyConflictError = orch_mod.IdempotencyConflictError
RealMediaVerticalSliceOrchestrator = orch_mod.RealMediaVerticalSliceOrchestrator
SliceActor = orch_mod.SliceActor
VerticalSliceRequest = orch_mod.VerticalSliceRequest


def _mismatch_error() -> type[Exception]:
    """Resolve the new typed refusal, failing the test loudly when it is absent."""
    error = getattr(orch_mod, "ActorRoleMismatchError", None)
    assert error is not None, "ActorRoleMismatchError is not implemented"
    return cast(type[Exception], error)


OPS = ("portrait.retouch_skin", omega.COLOR_OPERATIONS[1])


@pytest.fixture
def engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[RealMediaVerticalSliceOrchestrator, Path, Path]]:
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    db_path = tmp_path / "slice.db"
    cas_dir = tmp_path / "cas"
    orchestrator = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=cas_dir)
    orchestrator.register_actor("renderer-1", "studio_admin")
    yield orchestrator, db_path, cas_dir
    orchestrator.close()


def _request(source: Path, *, key: str = "k1") -> VerticalSliceRequest:
    return VerticalSliceRequest(
        project_id="proj-a",
        idempotency_key=key,
        source_path=str(source),
        source_in=Fraction(0, 1),
        source_out=Fraction(6, 24),
        frame_rate=FRAME_RATE,
        operations=OPS,
    )


def _actor(
    actor_id: str = "renderer-1",
    role: str | None = "studio_admin",
) -> SliceActor:
    """An in-process actor.

    ``role=None`` means "the durable row decides", which is what the HTTP surface
    now always uses (the body carries no role).  A concrete ``role`` models an
    in-process caller that already knows the role it expects.
    """
    return SliceActor(actor_id=actor_id, role=role)


def _count(db_path: Path, table: str) -> int:
    connection = sqlite3.connect(db_path)
    try:
        return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        connection.close()


def _db_actor(db_path: Path, actor_id: str = "renderer-1") -> tuple[str, str]:
    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            "SELECT role, status FROM media_slice_actors WHERE actor_id = ?", (actor_id,)
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return str(row[0]), str(row[1])


# --------------------------------------------------------------------------- #
# T1 / T4 — unknown and inactive actors
# --------------------------------------------------------------------------- #


def test_unknown_actor_is_refused(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards an unknown actor_id: it can never reserve a claim or seal a passport."""
    orchestrator, db_path, _ = engine
    with pytest.raises(ActorNotAuthorizedError):
        orchestrator.execute_vertical_slice(_request(input_media), _actor("ghost"))
    assert _count(db_path, "media_slice_claims") == 0
    assert _count(db_path, "media_slice_passports") == 0


def test_inactive_actor_is_refused(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards a suspended actor: status must be ACTIVE before any render runs."""
    orchestrator, db_path, _ = engine
    orchestrator.set_actor_status("renderer-1", "SUSPENDED")
    with pytest.raises(ActorNotAuthorizedError):
        orchestrator.execute_vertical_slice(_request(input_media), _actor())
    assert _count(db_path, "media_slice_passports") == 0


# --------------------------------------------------------------------------- #
# T2 / T3 — the body and the header are claims, the row is the authority
# --------------------------------------------------------------------------- #


def test_body_role_escalation_is_actor_role_mismatch(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards role escalation: body role != DB role must be refused, no rows written."""
    orchestrator, db_path, _ = engine
    with pytest.raises(_mismatch_error()):
        orchestrator.execute_vertical_slice(_request(input_media), _actor(role="renderer"))
    assert _count(db_path, "media_slice_claims") == 0
    assert _count(db_path, "media_slice_passports") == 0


def test_no_asserted_role_takes_the_durable_role_and_is_accepted(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """``role=None`` (what the HTTP surface always passes) trusts the row alone."""
    orchestrator, db_path, _ = engine
    result = orchestrator.execute_vertical_slice(_request(input_media), _actor(role=None))
    assert result.replayed is False
    assert result.passport.actor_role == "studio_admin"
    assert _count(db_path, "media_slice_passports") == 1


def test_a_disagreeing_asserted_role_is_refused_and_writes_no_passport(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """An in-process caller that asserts a role the row does not grant is refused."""
    orchestrator, db_path, _ = engine
    with pytest.raises(_mismatch_error()):
        orchestrator.execute_vertical_slice(_request(input_media), _actor(role="renderer"))
    assert _count(db_path, "media_slice_passports") == 0


# --------------------------------------------------------------------------- #
# T5 / T6 — the seal re-verifies the row it captured at the start of the run
# --------------------------------------------------------------------------- #


def test_deactivated_before_seal_writes_no_passport_and_releases_the_claim(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards revocation mid-run: a deactivated actor cannot seal; the claim is released."""
    orchestrator, db_path, cas_dir = engine

    def revoke() -> None:
        orchestrator.set_actor_status("renderer-1", "SUSPENDED")

    with pytest.raises(ActorNotAuthorizedError):
        orchestrator.execute_vertical_slice(_request(input_media), _actor(), before_seal=revoke)
    assert _count(db_path, "media_slice_passports") == 0
    # The IN_PROGRESS claim is released (deleted), not left stuck.
    assert _count(db_path, "media_slice_claims") == 0
    assert list(cas_dir.iterdir()) == []


def test_role_changed_before_seal_writes_no_passport(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards a mid-run role downgrade: the seal must compare against the captured role."""
    orchestrator, db_path, _ = engine

    def downgrade() -> None:
        orchestrator.register_actor("renderer-1", "renderer")

    with pytest.raises(_mismatch_error()):
        orchestrator.execute_vertical_slice(_request(input_media), _actor(), before_seal=downgrade)
    assert _count(db_path, "media_slice_passports") == 0
    assert _count(db_path, "media_slice_claims") == 0


# --------------------------------------------------------------------------- #
# T7 — revision decisions use the DB-derived actor
# --------------------------------------------------------------------------- #


def test_decision_role_spoof_is_refused_and_writes_no_decision(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards decision attribution: a spoofed body role must not record a decision."""
    orchestrator, db_path, _ = engine
    orchestrator.execute_vertical_slice(_request(input_media), _actor())
    with pytest.raises(_mismatch_error()):
        orchestrator.accept_or_reject_revision(
            "proj-a", "k1", _actor(role="renderer"), "ACCEPT", note="spoof"
        )
    assert _count(db_path, "media_slice_decisions") == 0


# --------------------------------------------------------------------------- #
# T8 — the passport records the DB row, field by field
# --------------------------------------------------------------------------- #


def test_passport_actor_fields_equal_the_database_row(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards passport attribution: actor_id and actor_role must equal the DB row."""
    orchestrator, db_path, _ = engine
    result = orchestrator.execute_vertical_slice(_request(input_media), _actor())
    db_role, _status = _db_actor(db_path)
    assert result.passport.actor_id == "renderer-1"
    assert result.passport.actor_role == db_role


def test_passport_role_ignores_a_role_forged_after_admission(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards the passport role source: it comes from the captured DB role, not the object.

    The ``before_seal`` seam forges the in-memory ``SliceActor.role`` after the
    admission check; a correct seal still writes the durable DB role.
    """
    orchestrator, db_path, _ = engine
    actor = _actor()

    def forge() -> None:
        object.__setattr__(actor, "role", "renderer")

    result = orchestrator.execute_vertical_slice(_request(input_media), actor, before_seal=forge)
    db_role, _status = _db_actor(db_path)
    assert db_role == "studio_admin"
    assert result.passport.actor_role == db_role
    assert result.passport.actor_id == "renderer-1"


# --------------------------------------------------------------------------- #
# T9 — replay is re-authorized, and a different actor is a conflict
# --------------------------------------------------------------------------- #


def test_replay_after_deactivation_is_refused(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards a stale replay: a deactivated actor gets 403, never the stored response."""
    orchestrator, _, _ = engine
    orchestrator.execute_vertical_slice(_request(input_media), _actor())
    orchestrator.set_actor_status("renderer-1", "SUSPENDED")
    with pytest.raises(ActorNotAuthorizedError):
        orchestrator.execute_vertical_slice(_request(input_media), _actor())


def test_replay_after_downgrade_is_refused(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards a downgraded replay: the passport role no longer matches the DB role."""
    orchestrator, _, _ = engine
    orchestrator.execute_vertical_slice(_request(input_media), _actor())
    orchestrator.register_actor("renderer-1", "renderer")
    with pytest.raises(_mismatch_error()):
        orchestrator.execute_vertical_slice(_request(input_media), _actor(role="renderer"))


def test_replay_with_a_different_actor_is_a_conflict(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    """Guards replay ownership: the same key replayed by another actor is a 409, not a replay."""
    orchestrator, _, _ = engine
    orchestrator.register_actor("renderer-2", "studio_admin")
    orchestrator.execute_vertical_slice(_request(input_media), _actor())
    with pytest.raises(IdempotencyConflictError):
        orchestrator.execute_vertical_slice(
            _request(input_media), _actor("renderer-2", "studio_admin")
        )


def test_replay_recheck_happens_after_a_mid_call_deactivation(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path],
    input_media: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guards ordering: the in-transaction actor check runs before the replay lookup.

    The seam deactivates the actor *after* the preflight and *before* the claim
    transaction; a replay must then be refused instead of returning the stored
    passport.  A mutant that moves the replay lookup ahead of the actor check
    would return the stored response and fail this test.
    """
    orchestrator, _, _ = engine
    orchestrator.execute_vertical_slice(_request(input_media), _actor())

    original = orchestrator._compute_request_sha256

    def deactivate_after_fingerprint(request: VerticalSliceRequest) -> str:
        digest = original(request)
        orchestrator.set_actor_status("renderer-1", "SUSPENDED")
        return digest

    monkeypatch.setattr(orchestrator, "_compute_request_sha256", deactivate_after_fingerprint)
    with pytest.raises(ActorNotAuthorizedError):
        orchestrator.execute_vertical_slice(_request(input_media), _actor())


def test_rbac_check_runs_inside_begin_immediate(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path],
    input_media: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guards the lock window: every actor check runs inside BEGIN IMMEDIATE.

    A second connection with ``busy_timeout=0`` cannot acquire the write lock
    while ``_require_actor`` runs, which proves the check is inside the short
    write transaction and not racing a concurrent writer.
    """
    orchestrator, db_path, _ = engine
    probes: list[bool] = []
    original = orchestrator._require_actor

    def probing(connection: sqlite3.Connection, actor: SliceActor) -> str:
        other = sqlite3.connect(db_path, timeout=0.0, isolation_level=None)
        try:
            other.execute("PRAGMA busy_timeout=0")
            try:
                other.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                probes.append(True)
            else:
                probes.append(False)
                other.execute("ROLLBACK")
        finally:
            other.close()
        return original(connection, actor)

    monkeypatch.setattr(orchestrator, "_require_actor", probing)
    orchestrator.execute_vertical_slice(_request(input_media), _actor())
    assert probes, "the actor check never ran"
    assert all(probes), "an actor check ran outside BEGIN IMMEDIATE"
