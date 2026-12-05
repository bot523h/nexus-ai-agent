"""LK-1: the claim is a lease, and the lease is fenced by an epoch.

Before this file the slice reserved ``(project_id, idempotency_key)`` as
``IN_PROGRESS`` and refused every later attempt with a permanent ``409``.  A
worker that died between the claim and the seal therefore held the key forever:
the retry could not proceed, and nothing recorded that the owner was gone.

The contract these tests pin:

* the row carries ``claim_epoch`` and ``lease_expires_ns``;
* ``NEXUS_MEDIA_SLICE_CLAIM_TTL_S`` decides how long a lease lives, is validated
  to ``[60, 86400]`` and defaults to 900 s -- a typo is a configuration error,
  never a silent clamp;
* a **live** lease still refuses (a second worker may not run the same render);
* an **expired** lease is reclaimed with ``claim_epoch + 1`` and the render runs;
* the previous owner's epoch is now stale, so its CAS record, its seal and its
  rollback are all refused -- the new owner's row and passport survive.

Every test here fails on the pre-LK-1 tree: there is no such column, so the
"reclaimed" cases are permanent refusals and the stale-epoch cases cannot even
be expressed.
"""

from __future__ import annotations

import sqlite3
import time
from fractions import Fraction
from pathlib import Path

import pytest
from real_media_fixtures import FRAME_RATE, synthetic_audio, synthetic_frames

from nexus_ai_agent.creative.real_media_vertical_slice import media_container_io as io
from nexus_ai_agent.creative.real_media_vertical_slice import (
    portrait_scene_omega_executor as omega,
)
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
    MediaSliceConfigurationError,
)
from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
    CLAIM_TTL_DEFAULT_S,
    CLAIM_TTL_MAX_S,
    CLAIM_TTL_MIN_S,
    ClaimEpochStaleError,
    RealMediaVerticalSliceOrchestrator,
    SliceActor,
    SliceStateError,
    VerticalSliceRequest,
    _claim_ttl_seconds,
)

FPS = FRAME_RATE


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def test_the_default_lease_is_fifteen_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_CLAIM_TTL_S", raising=False)
    assert CLAIM_TTL_DEFAULT_S == 900
    assert _claim_ttl_seconds() == 900


@pytest.mark.parametrize("value", [CLAIM_TTL_MIN_S, 1800, CLAIM_TTL_MAX_S])
def test_a_ttl_inside_the_range_is_accepted(monkeypatch: pytest.MonkeyPatch, value: int) -> None:
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_CLAIM_TTL_S", f"  {value}  ")
    assert _claim_ttl_seconds() == value


@pytest.mark.parametrize("value", [CLAIM_TTL_MIN_S - 1, CLAIM_TTL_MAX_S + 1, 0, -900])
def test_a_ttl_outside_the_range_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, value: int
) -> None:
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_CLAIM_TTL_S", str(value))
    with pytest.raises(MediaSliceConfigurationError):
        _claim_ttl_seconds()


@pytest.mark.parametrize("value", ["900s", "", "  ", "9.5"])
def test_a_non_integer_ttl_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_CLAIM_TTL_S", value)
    if value.strip() == "":
        # Empty and whitespace mean "unset", not "zero": the default applies.
        assert _claim_ttl_seconds() == CLAIM_TTL_DEFAULT_S
    else:
        with pytest.raises(MediaSliceConfigurationError):
            _claim_ttl_seconds()


@pytest.mark.parametrize("value", [True, False, 900.0, "900"])
def test_an_explicit_ttl_must_be_a_real_int(value: object) -> None:
    with pytest.raises(MediaSliceConfigurationError):
        _claim_ttl_seconds(value)  # type: ignore[arg-type]


def test_the_orchestrator_reports_the_ttl_it_was_built_with(tmp_path: Path) -> None:
    orchestrator = RealMediaVerticalSliceOrchestrator(
        db_path=tmp_path / "e.db", cas_dir=tmp_path / "cas", claim_ttl_s=120
    )
    try:
        assert orchestrator.claim_ttl_s() == 120
    finally:
        orchestrator.close()


# --------------------------------------------------------------------------- #
# The lease itself
# --------------------------------------------------------------------------- #


def _engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, ttl: int | None = None
) -> RealMediaVerticalSliceOrchestrator:
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_CLAIM_TTL_S", raising=False)
    orchestrator = RealMediaVerticalSliceOrchestrator(
        db_path=tmp_path / "e.db", cas_dir=tmp_path / "cas", claim_ttl_s=ttl
    )
    orchestrator.register_actor("r", "studio_admin")
    return orchestrator


def _request(source: Path, key: str = "k1") -> VerticalSliceRequest:
    return VerticalSliceRequest(
        project_id="proj-a",
        idempotency_key=key,
        source_path=str(source),
        source_in=Fraction(0, 1),
        source_out=Fraction(6, 24),
        frame_rate=FPS,
        operations=(omega.COLOR_OPERATIONS[0],),
    )


def _source(tmp_path: Path) -> Path:
    return io.encode_media_container(
        tmp_path / "s.avi",
        synthetic_frames(),
        frame_rate=FPS,
        audio_pcm=synthetic_audio(),
        audio_sample_rate=48000,
    )


def _row(tmp_path: Path, key: str = "k1") -> sqlite3.Row | None:
    connection = sqlite3.connect(tmp_path / "e.db")
    connection.row_factory = sqlite3.Row
    try:
        # ``fetchone`` is typed ``Any`` on a plain connection; the row factory above
        # is what makes it a sqlite3.Row, so the annotation stays honest here.
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM media_slice_claims WHERE project_id = 'proj-a' AND idempotency_key = ?",
            (key,),
        ).fetchone()
        return row
    finally:
        connection.close()


def _expire(tmp_path: Path, key: str = "k1") -> None:
    """Make the lease look like it was written long ago (no sleeping in tests)."""
    connection = sqlite3.connect(tmp_path / "e.db")
    try:
        connection.execute(
            "UPDATE media_slice_claims SET lease_expires_ns = ? "
            "WHERE project_id = 'proj-a' AND idempotency_key = ?",
            (time.time_ns() - 1, key),
        )
        connection.commit()
    finally:
        connection.close()


def _seed_in_progress(
    tmp_path: Path, *, request_sha: str, lease_expires_ns: int, epoch: int = 0
) -> None:
    connection = sqlite3.connect(tmp_path / "e.db")
    try:
        connection.execute(
            "INSERT INTO media_slice_claims (project_id, idempotency_key, request_sha256, "
            "status, created_at, updated_at, claim_epoch, lease_expires_ns) "
            "VALUES ('proj-a', 'k1', ?, 'IN_PROGRESS', 't', 't', ?, ?)",
            (request_sha, epoch, lease_expires_ns),
        )
        connection.commit()
    finally:
        connection.close()


def test_a_live_lease_refuses_the_second_worker_and_says_when_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orchestrator = _engine(tmp_path, monkeypatch)
    try:
        source = _source(tmp_path)
        request = _request(source)
        _seed_in_progress(
            tmp_path,
            request_sha=orchestrator._compute_request_sha256(request),
            lease_expires_ns=time.time_ns() + 600 * 1_000_000_000,
        )
        with pytest.raises(SliceStateError) as caught:
            orchestrator.execute_vertical_slice(request, SliceActor("r", "studio_admin"))
        assert "lease" in str(caught.value)
        row = _row(tmp_path)
        assert row is not None
        assert int(row["claim_epoch"]) == 0, "a refusal must not consume the lease"
    finally:
        orchestrator.close()


def test_an_expired_lease_is_reclaimed_with_the_next_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry succeeds, and the epoch says a takeover happened."""
    orchestrator = _engine(tmp_path, monkeypatch)
    try:
        source = _source(tmp_path)
        request = _request(source)
        _seed_in_progress(
            tmp_path,
            request_sha=orchestrator._compute_request_sha256(request),
            lease_expires_ns=time.time_ns() - 1,
        )
        result = orchestrator.execute_vertical_slice(request, SliceActor("r", "studio_admin"))
        assert result.passport.idempotency_key == "k1"
        row = _row(tmp_path)
        assert row is not None
        assert str(row["status"]) == "COMPLETED"
        assert int(row["claim_epoch"]) == 1, "a reclaim must advance the epoch"
        assert int(row["lease_expires_ns"]) == 0, "a finished claim holds no lease"
    finally:
        orchestrator.close()


def test_a_pre_existing_row_without_a_deadline_is_reclaimable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database written before this round has no deadline, i.e. no known owner."""
    orchestrator = _engine(tmp_path, monkeypatch)
    try:
        source = _source(tmp_path)
        request = _request(source)
        _seed_in_progress(
            tmp_path,
            request_sha=orchestrator._compute_request_sha256(request),
            lease_expires_ns=0,
        )
        result = orchestrator.execute_vertical_slice(request, SliceActor("r", "studio_admin"))
        assert result.passport.project_id == "proj-a"
        row = _row(tmp_path)
        assert row is not None
        assert int(row["claim_epoch"]) == 1, "an undated row is treated as an expired claim"
    finally:
        orchestrator.close()


def test_the_cas_record_renews_the_lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orchestrator = _engine(tmp_path, monkeypatch, ttl=120)
    try:
        source = _source(tmp_path)
        request = _request(source)
        captured: list[int] = []
        real_record = orchestrator._record_claim_cas

        def _spy(request_: VerticalSliceRequest, path: Path, sha: str, epoch: int) -> None:
            before = _row(tmp_path)
            assert before is not None
            captured.append(int(before["lease_expires_ns"]))
            real_record(request_, path, sha, epoch)

        monkeypatch.setattr(orchestrator, "_record_claim_cas", _spy)
        orchestrator.execute_vertical_slice(request, SliceActor("r", "studio_admin"))
        assert captured, "the CAS phase must run through the lease"
        assert captured[0] > 0
    finally:
        orchestrator.close()


def test_a_stale_epoch_cannot_seal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker whose lease was reclaimed while it rendered must seal nothing.

    The takeover is injected through the ``before_seal`` hook, which is exactly
    the window in which a slow render loses its lease: CAS bytes exist, the seal
    transaction has not opened, and another worker has already reclaimed the row.
    """
    orchestrator = _engine(tmp_path, monkeypatch)
    try:
        source = _source(tmp_path)
        request = _request(source)

        def _another_worker_takes_over() -> None:
            connection = sqlite3.connect(tmp_path / "e.db")
            try:
                connection.execute(
                    "UPDATE media_slice_claims SET claim_epoch = claim_epoch + 1, "
                    "lease_expires_ns = ? WHERE project_id = 'proj-a' "
                    "AND idempotency_key = 'k1'",
                    (time.time_ns() + 600 * 1_000_000_000,),
                )
                connection.commit()
            finally:
                connection.close()

        with pytest.raises(ClaimEpochStaleError):
            orchestrator.execute_vertical_slice(
                request, SliceActor("r", "studio_admin"), before_seal=_another_worker_takes_over
            )
        connection = sqlite3.connect(tmp_path / "e.db")
        try:
            passports = connection.execute("SELECT COUNT(*) FROM media_slice_passports").fetchone()[
                0
            ]
        finally:
            connection.close()
        assert passports == 0, "a stale worker must not leave a sealed passport"
    finally:
        orchestrator.close()


def test_a_stale_claim_is_never_deleted_by_the_worker_that_lost_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orchestrator = _engine(tmp_path, monkeypatch)
    try:
        source = _source(tmp_path)
        request = _request(source)
        _seed_in_progress(
            tmp_path,
            request_sha=orchestrator._compute_request_sha256(request),
            lease_expires_ns=time.time_ns() + 600 * 1_000_000_000,
            epoch=4,
        )
        orchestrator._abandon_claim(request, claim_epoch=3)  # the stale worker
        row = _row(tmp_path)
        assert row is not None and int(row["claim_epoch"]) == 4

        orchestrator._abandon_claim(request, claim_epoch=4)  # the current owner
        assert _row(tmp_path) is None
    finally:
        orchestrator.close()


def test_a_legacy_claims_table_gains_the_lease_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opening an old database migrates it instead of raising ``no such column``."""
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    db = tmp_path / "e.db"
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "CREATE TABLE media_slice_claims (project_id TEXT NOT NULL, "
            "idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL, "
            "status TEXT NOT NULL, cas_path TEXT, cas_sha256 TEXT, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "PRIMARY KEY (project_id, idempotency_key))"
        )
        connection.commit()
    finally:
        connection.close()

    orchestrator = RealMediaVerticalSliceOrchestrator(
        db_path=db, cas_dir=tmp_path / "cas", claim_ttl_s=300
    )
    try:
        columns = {
            str(row[1])
            for row in sqlite3.connect(db)
            .execute("PRAGMA table_info(media_slice_claims)")
            .fetchall()
        }
        assert {"claim_epoch", "lease_expires_ns"} <= columns
    finally:
        orchestrator.close()
