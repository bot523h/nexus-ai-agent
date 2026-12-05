"""Durable orchestrator: three-phase claims, keyring, passport chain, CAS and GC."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from real_media_fixtures import FRAME_RATE

from nexus_ai_agent.creative.real_media_vertical_slice import (
    portrait_scene_omega_executor as omega,
)
from nexus_ai_agent.creative.real_media_vertical_slice import (
    vertical_slice_orchestrator as orch_mod,
)
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
    MediaDecodeError,
    MediaLimits,
    MediaResourceLimitExceededError,
    MediaSliceConfigurationError,
    decode_media,
)
from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
    ActorNotAuthorizedError,
    IdempotencyConflictError,
    ProjectNotAllowedError,
    RealMediaVerticalSliceOrchestrator,
    SliceActor,
    SliceRequestValidationError,
    SliceRevisionDecisionError,
    SliceStateError,
    VerticalSliceRequest,
    configured_projects,
)

FPS = FRAME_RATE
OPS = ("portrait.retouch_skin", omega.COLOR_OPERATIONS[1])
PERMUTED = (omega.COLOR_OPERATIONS[1], "portrait.retouch_skin")


@pytest.fixture
def engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[RealMediaVerticalSliceOrchestrator, Path, Path]]:
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a,proj-b")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    db_path = tmp_path / "slice.db"
    cas_dir = tmp_path / "cas"
    orchestrator = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=cas_dir)
    orchestrator.register_actor("renderer-1", "studio_admin")
    yield orchestrator, db_path, cas_dir
    orchestrator.close()


def _request(
    source: Path,
    *,
    key: str = "k1",
    operations: tuple[str, ...] = OPS,
    crossfade_law: str = "cut",
    export_profile: str = "lossless_avi",
    project_id: str = "proj-a",
    source_in: Fraction = Fraction(0, 1),
    source_out: Fraction = Fraction(6, 24),
) -> VerticalSliceRequest:
    return VerticalSliceRequest(
        project_id=project_id,
        idempotency_key=key,
        source_path=str(source),
        source_in=source_in,
        source_out=source_out,
        frame_rate=FPS,
        operations=operations,
        crossfade_law=crossfade_law,
        export_profile=export_profile,
    )


def _actor(actor_id: str = "renderer-1", role: str = "studio_admin") -> SliceActor:
    return SliceActor(actor_id=actor_id, role=role)


def _one_slice(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path],
    source: Path,
    **kwargs: Any,
) -> object:
    orchestrator = engine[0]
    return orchestrator.execute_vertical_slice(
        _request(source, **kwargs),
        _actor(),
    )


# --------------------------------------------------------------------------- #
# Configuration, keyring and lifecycle
# --------------------------------------------------------------------------- #


def test_engine_uses_wal_and_records_only_a_key_fingerprint(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path],
) -> None:
    """KY-1: the ledger holds a key_id and a fingerprint - never key bytes."""
    orchestrator, db_path, _ = engine
    connection = sqlite3.connect(db_path)
    try:
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        row = connection.execute(
            "SELECT key_id, fingerprint FROM media_slice_keyring_v2 WHERE id = 1"
        ).fetchone()
        legacy = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'media_slice_keyring'"
        ).fetchone()
    finally:
        connection.close()
    assert mode == "wal"
    assert legacy is None
    assert row is not None
    key_id, fingerprint = row
    assert key_id == "media-slice-key-1"
    assert len(fingerprint) == 64 and int(fingerprint, 16) >= 0
    # The fingerprint names the key; it must not *be* the key.
    assert fingerprint != orchestrator._signing_key.hex()
    keyfile = db_path.with_name(db_path.name + ".keyring")
    assert keyfile.exists()
    assert stat.S_IMODE(os.stat(keyfile).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(keyfile.parent).st_mode) == 0o700
    assert orchestrator.allowed_projects == {"proj-a", "proj-b"}
    with orchestrator:
        assert orchestrator.cas_dir.exists()
    with pytest.raises(SliceStateError):
        orchestrator._connection()


def test_configured_key_is_accepted_and_short_keys_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", "ab" * 32)
    orchestrator = RealMediaVerticalSliceOrchestrator(
        db_path=tmp_path / "k.db", cas_dir=tmp_path / "cas"
    )
    assert orchestrator._signing_key == bytes.fromhex("ab" * 32)
    orchestrator.close()
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", "short")
    with pytest.raises(MediaSliceConfigurationError):
        RealMediaVerticalSliceOrchestrator(db_path=tmp_path / "k2.db", cas_dir=tmp_path / "cas2")


def test_fail_closed_without_a_configured_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    with pytest.raises(MediaSliceConfigurationError):
        RealMediaVerticalSliceOrchestrator(
            db_path=tmp_path / "a.db", cas_dir=tmp_path / "cas", require_configured_key=True
        )
    monkeypatch.setenv("NEXUS_ENV", "production")
    with pytest.raises(MediaSliceConfigurationError):
        RealMediaVerticalSliceOrchestrator(db_path=tmp_path / "b.db", cas_dir=tmp_path / "cas2")


def test_keyfile_is_reused_when_the_database_key_row_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    db_path = tmp_path / "reuse.db"
    first = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    key = first._signing_key
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("DELETE FROM media_slice_keyring_v2")
        connection.commit()
    finally:
        connection.close()
    first.close()
    second = RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")
    assert second._signing_key == key


def test_configured_projects_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", " good, bad id ,also-ok,")
    assert configured_projects() == ["also-ok", "good"]
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "")
    assert configured_projects() == []


# --------------------------------------------------------------------------- #
# Request and actor validation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "kwargs,error",
    [
        ({"project_id": "bad id"}, SliceRequestValidationError),
        ({"key": "bad key"}, SliceRequestValidationError),
        ({"operations": ()}, SliceRequestValidationError),
        ({"operations": ("portrait.unknown",)}, SliceRequestValidationError),
        ({"crossfade_law": "wipe"}, SliceRequestValidationError),
        ({"export_profile": "prores"}, SliceRequestValidationError),
        ({"source_out": Fraction(0, 1)}, SliceRequestValidationError),
    ],
)
def test_request_validation(kwargs: dict[str, object], error: type[Exception]) -> None:
    with pytest.raises(error):
        _request(Path("x"), **kwargs)  # type: ignore[arg-type]


def test_request_rejects_inexact_time_and_bad_rate() -> None:
    with pytest.raises(TypeError):
        VerticalSliceRequest(
            project_id="proj-a",
            idempotency_key="k",
            source_path="x",
            source_in=0.0,  # type: ignore[arg-type]
            source_out=Fraction(1, 1),
            frame_rate=FPS,
            operations=OPS,
        )
    with pytest.raises(SliceRequestValidationError):
        VerticalSliceRequest(
            project_id="proj-a",
            idempotency_key="k",
            source_path="x",
            source_in=Fraction(0, 1),
            source_out=Fraction(1, 1),
            frame_rate=Fraction(0, 1),
            operations=OPS,
        )
    with pytest.raises(SliceRequestValidationError):
        VerticalSliceRequest(
            project_id="proj-a",
            idempotency_key="k",
            source_path="",
            source_in=Fraction(0, 1),
            source_out=Fraction(1, 1),
            frame_rate=FPS,
            operations=OPS,
        )
    request = _request(Path("x"))
    assert request.span.duration == Fraction(6, 24)


def test_actor_validation(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator = engine[0]
    with pytest.raises(SliceRequestValidationError):
        SliceActor(actor_id="", role="studio_admin")
    with pytest.raises(ActorNotAuthorizedError):
        SliceActor(actor_id="a", role="viewer")
    with pytest.raises(ActorNotAuthorizedError):
        orchestrator.register_actor("a", "viewer")
    with pytest.raises(ActorNotAuthorizedError):
        orchestrator.execute_vertical_slice(_request(input_media), _actor("ghost"))


# --------------------------------------------------------------------------- #
# Execution, replay and idempotency
# --------------------------------------------------------------------------- #


def test_execute_seals_a_full_passport(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator = engine[0]
    result = orchestrator.execute_vertical_slice(_request(input_media), _actor())
    passport = result.passport
    assert not result.replayed
    assert result.report is not None
    assert passport.schema == orch_mod.PASSPORT_SCHEMA
    assert passport.frame_count == 6
    assert passport.width == 56 and passport.height == 40
    assert passport.frame_rate == "24/1"
    assert passport.sequence == 1
    assert passport.prev_passport_sha256 == "0" * 64
    assert len(passport.stage_receipts) == 7
    assert [receipt["stage"] for receipt in passport.stage_receipts] == [
        "ingest_probe",
        "plan_lock",
        "decode_trim",
        "effect_stack_exec",
        "cas_encode_fsync",
        "independent_decode_verify",
        "passport_seal",
    ]
    assert len(passport.merkle_root_hex) == 64
    assert passport.bit_exact is True
    assert passport.psnr_db is None
    assert Path(passport.cas_path).exists()
    assert passport.cas_byte_size == Path(passport.cas_path).stat().st_size
    assert orchestrator.verify_full_media_passport("proj-a", "k1").valid


def test_replay_is_byte_identical_and_adds_no_new_blob(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator, _, cas_dir = engine
    first = orchestrator.execute_vertical_slice(_request(input_media), _actor())
    before = sorted(p.name for p in cas_dir.iterdir())
    second = orchestrator.execute_vertical_slice(_request(input_media), _actor())
    after = sorted(p.name for p in cas_dir.iterdir())
    assert second.replayed
    assert second.report is None
    assert second.passport.sha256() == first.passport.sha256()
    assert before == after


def test_idempotency_conflict_on_every_fingerprinted_field(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator = engine[0]
    orchestrator.execute_vertical_slice(_request(input_media), _actor())
    base_sha = orchestrator._compute_request_sha256(_request(input_media))
    variants = [
        _request(input_media, operations=PERMUTED),
        _request(input_media, crossfade_law="dissolve_12f"),
        _request(input_media, source_in=Fraction(1, 24)),
        # ``source_out`` alone must change the fingerprint: the trim end is part of
        # what was asked for, and a mutant that drops it from the payload would
        # otherwise let a different slice replay as this one.
        _request(input_media, source_out=Fraction(4, 24)),
        _request(input_media, export_profile="web_mp4"),
    ]
    for variant in variants:
        assert orchestrator._compute_request_sha256(variant) != base_sha
        with pytest.raises(IdempotencyConflictError):
            orchestrator.execute_vertical_slice(variant, _actor())


def test_operation_order_and_crossfade_law_change_the_cas_digest(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator = engine[0]
    forward = orchestrator.execute_vertical_slice(_request(input_media, key="a"), _actor())
    reverse = orchestrator.execute_vertical_slice(
        _request(input_media, key="b", operations=PERMUTED), _actor()
    )
    cut = orchestrator.execute_vertical_slice(
        _request(input_media, key="c", crossfade_law="dissolve_24f"), _actor()
    )
    assert forward.passport.cas_sha256 != reverse.passport.cas_sha256
    assert forward.passport.cas_sha256 != cut.passport.cas_sha256
    cut_frames = decode_media(forward.passport.cas_path).video_frames_rgb
    fade_frames = decode_media(cut.passport.cas_path).video_frames_rgb
    assert float(fade_frames[0].mean()) < 0.5 * float(cut_frames[0].mean())
    assert float(fade_frames[-1].mean()) < 0.5 * float(cut_frames[-1].mean())
    assert float(fade_frames[0].mean()) < float(fade_frames[2].mean())
    assert float(fade_frames[-1].mean()) < float(fade_frames[-3].mean())
    assert cut.passport.sequence == 3
    assert cut.passport.prev_passport_sha256 == reverse.passport.sha256()


def test_mp4_export_profile_seals_and_verifies(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator = engine[0]
    result = orchestrator.execute_vertical_slice(
        _request(input_media, export_profile="web_mp4"), _actor()
    )
    assert result.passport.container_format == "mp4"
    assert result.passport.psnr_db is not None
    assert result.passport.bit_exact is False
    assert orchestrator.verify_full_media_passport("proj-a", "k1").valid


def test_project_allowlist_blocks_before_any_write(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator = engine[0]
    with pytest.raises(ProjectNotAllowedError):
        orchestrator.execute_vertical_slice(_request(input_media, project_id="unknown"), _actor())


def test_resource_limit_failure_cleans_claim_and_cas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, input_media: Path
) -> None:
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    cas_dir = tmp_path / "cas"
    orchestrator = RealMediaVerticalSliceOrchestrator(
        db_path=tmp_path / "l.db",
        cas_dir=cas_dir,
        limits=MediaLimits(max_frames=2),
    )
    orchestrator.register_actor("renderer-1", "studio_admin")
    with pytest.raises(MediaResourceLimitExceededError):
        orchestrator.execute_vertical_slice(_request(input_media), _actor())
    connection = sqlite3.connect(tmp_path / "l.db")
    try:
        claims = connection.execute("SELECT COUNT(*) FROM media_slice_claims").fetchone()[0]
    finally:
        connection.close()
    assert claims == 0
    assert [p.name for p in cas_dir.iterdir()] == []
    orchestrator.close()


def test_fps_mismatch_is_refused(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator = engine[0]
    request = VerticalSliceRequest(
        project_id="proj-a",
        idempotency_key="k1",
        source_path=str(input_media),
        source_in=Fraction(0, 1),
        source_out=Fraction(6, 24),
        frame_rate=Fraction(25, 1),
        operations=OPS,
    )
    with pytest.raises(MediaDecodeError):
        orchestrator.execute_vertical_slice(request, _actor())


def test_revoked_actor_between_phases_rolls_back(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator, _, cas_dir = engine
    orchestrator.register_actor("renderer-2", "renderer")

    def revoke() -> None:
        orchestrator.set_actor_status("renderer-2", "SUSPENDED")

    with pytest.raises(ActorNotAuthorizedError):
        orchestrator.execute_vertical_slice(
            _request(input_media), _actor("renderer-2", "renderer"), before_seal=revoke
        )
    assert orchestrator.load_passport("proj-a", "k1") is None
    connection = sqlite3.connect(engine[1])
    try:
        claims = connection.execute("SELECT COUNT(*) FROM media_slice_claims").fetchone()[0]
    finally:
        connection.close()
    assert claims == 0
    assert list(cas_dir.iterdir()) == []


# --------------------------------------------------------------------------- #
# Verification failure modes
# --------------------------------------------------------------------------- #


def test_missing_passport_is_reported(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path],
) -> None:
    audit = engine[0].verify_full_media_passport("proj-a", "nope")
    assert not audit.valid
    assert audit.reason == "PASSPORT_NOT_FOUND"
    assert audit.passport is None
    assert not audit.ok
    assert engine[0].load_passport("proj-a", "nope") is None


def test_cas_byte_tamper_is_detected(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    result = _one_slice(engine, input_media)
    path = Path(result.passport.cas_path)  # type: ignore[attr-defined]
    payload = bytearray(path.read_bytes())
    payload[len(payload) // 2] ^= 0xFF
    path.write_bytes(bytes(payload))
    audit = engine[0].verify_full_media_passport("proj-a", "k1")
    assert not audit.valid
    assert audit.reason == "CAS_ARTIFACT_CORRUPTED"


def test_deleted_cas_file_is_detected(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    result = _one_slice(engine, input_media)
    Path(result.passport.cas_path).unlink()  # type: ignore[attr-defined]
    audit = engine[0].verify_full_media_passport("proj-a", "k1")
    assert audit.reason == "CAS_ARTIFACT_CORRUPTED"


def _rewrite_passport(db_path: Path, mutate: object) -> None:
    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            "SELECT passport_json FROM media_slice_passports WHERE project_id='proj-a'"
        ).fetchone()
        data = json.loads(row[0])
        mutate(data)  # type: ignore[operator]
        connection.execute(
            "UPDATE media_slice_passports SET passport_json=? WHERE project_id='proj-a'",
            (json.dumps(data, sort_keys=True, separators=(",", ":")),),
        )
        connection.commit()
    finally:
        connection.close()


def test_passport_tamper_is_detected(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    _one_slice(engine, input_media)

    def bump(data: dict[str, object]) -> None:
        data["merkle_root_hex"] = "f" * 64

    _rewrite_passport(engine[1], bump)
    audit = engine[0].verify_full_media_passport("proj-a", "k1")
    assert not audit.valid
    assert "SIGNATURE_MISMATCH" in audit.reasons
    assert "MERKLE_ROOT_MISMATCH" in audit.reasons


def test_schema_mismatch_is_detected(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    _one_slice(engine, input_media)
    _rewrite_passport(engine[1], lambda data: data.__setitem__("schema", "wrong"))
    audit = engine[0].verify_full_media_passport("proj-a", "k1")
    assert "SCHEMA_MISMATCH" in audit.reasons


def test_chain_link_and_predecessor_are_verified(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    _one_slice(engine, input_media, key="k1")
    _one_slice(engine, input_media, key="k2")
    connection = sqlite3.connect(engine[1])
    try:
        connection.execute("DELETE FROM media_slice_passports WHERE idempotency_key='k1'")
        connection.commit()
    finally:
        connection.close()
    audit = engine[0].verify_full_media_passport("proj-a", "k2")
    assert "PREDECESSOR_MISSING" in audit.reasons


def test_genesis_link_mismatch_is_detected(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    _one_slice(engine, input_media)
    _rewrite_passport(engine[1], lambda data: data.__setitem__("prev_passport_sha256", "1" * 64))
    audit = engine[0].verify_full_media_passport("proj-a", "k1")
    assert "CHAIN_LINK_MISMATCH" in audit.reasons


def test_decode_header_mismatch_is_detected(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path],
    input_media: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_slice(engine, input_media)
    real_decode = decode_media

    def wrong_header(path: Path, **kwargs: object) -> object:
        stream = real_decode(path, **kwargs)  # type: ignore[arg-type]
        return replace(stream, width=stream.width + 1)

    monkeypatch.setattr(orch_mod, "decode_media", wrong_header)
    audit = engine[0].verify_full_media_passport("proj-a", "k1")
    assert "DECODE_HEADER_MISMATCH" in audit.reasons


def test_unreadable_cas_is_detected(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path],
    input_media: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _one_slice(engine, input_media)

    def unreadable(path: Path, **kwargs: object) -> object:
        raise MediaDecodeError("cannot decode")

    monkeypatch.setattr(orch_mod, "decode_media", unreadable)
    audit = engine[0].verify_full_media_passport("proj-a", "k1")
    assert "CAS_ARTIFACT_UNREADABLE" in audit.reasons


# --------------------------------------------------------------------------- #
# Revocation decisions and GC
# --------------------------------------------------------------------------- #


def test_accept_and_reject_decisions(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator = engine[0]
    _one_slice(engine, input_media)
    accepted = orchestrator.accept_or_reject_revision(
        "proj-a", "k1", _actor(), "ACCEPT", note="looks right"
    )
    assert accepted.decision == "ACCEPT"
    assert orchestrator.load_decision("proj-a", "k1") == accepted
    rejected = orchestrator.accept_or_reject_revision("proj-a", "k1", _actor(), "REJECT")
    assert rejected.decision == "REJECT"
    assert orchestrator.load_decision("proj-a", "missing") is None
    with pytest.raises(SliceRevisionDecisionError):
        orchestrator.accept_or_reject_revision("proj-a", "k1", _actor(), "MAYBE")
    with pytest.raises(SliceRevisionDecisionError):
        orchestrator.accept_or_reject_revision("proj-a", "nope", _actor(), "ACCEPT")
    with pytest.raises(ProjectNotAllowedError):
        orchestrator.accept_or_reject_revision("other", "k1", _actor(), "ACCEPT")
    orchestrator.set_actor_status("renderer-1", "SUSPENDED")
    with pytest.raises(ActorNotAuthorizedError):
        orchestrator.accept_or_reject_revision("proj-a", "k1", _actor(), "ACCEPT")


def test_gc_removes_only_unreferenced_blobs(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path], input_media: Path
) -> None:
    orchestrator, _, cas_dir = engine
    sealed = _one_slice(engine, input_media)
    sealed_path = Path(sealed.passport.cas_path)  # type: ignore[attr-defined]
    orphan = cas_dir / "orphan.avi"
    orphan.write_bytes(b"orphan")
    in_progress = cas_dir / "inflight.avi"
    in_progress.write_bytes(b"inflight")
    connection = sqlite3.connect(engine[1])
    try:
        connection.execute(
            "INSERT INTO media_slice_claims (project_id, idempotency_key, request_sha256, "
            "status, cas_path, cas_sha256, created_at, updated_at) "
            "VALUES ('proj-a', 'inflight', 'x', 'IN_PROGRESS', ?, 'y', 't', 't')",
            (str(in_progress),),
        )
        connection.commit()
    finally:
        connection.close()
    directory = cas_dir / "not-a-file"
    directory.mkdir()
    removed = orchestrator.gc_unreferenced_cas_blobs()
    assert removed == 1
    assert not orphan.exists()
    assert in_progress.exists()
    assert sealed_path.exists()
    assert directory.exists()


def test_gc_tolerates_a_vanished_entry(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator, _, cas_dir = engine
    ghost = cas_dir / "ghost.avi"
    ghost.write_bytes(b"ghost")
    real_lstat = os.lstat

    def flaky_lstat(path: str | bytes | os.PathLike[str] | os.PathLike[bytes]) -> os.stat_result:
        if str(path).endswith("ghost.avi"):
            raise OSError("gone")
        return real_lstat(path)

    monkeypatch.setattr(os, "lstat", flaky_lstat)
    assert orchestrator.gc_unreferenced_cas_blobs() == 0


def test_the_cas_write_fsyncs_the_file_then_the_directory(
    engine: tuple[RealMediaVerticalSliceOrchestrator, Path, Path],
    input_media: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``fsync(file) -> os.replace -> fsync(parent)``, in that order.

    A rename that is not followed by a directory ``fsync`` survives a crash as a
    name with no data; a rename that happens before the file ``fsync`` can publish
    a truncated file.  The ordering is the whole guarantee, so it is recorded
    rather than assumed: without this test, deleting the parent ``fsync`` (or
    moving it before the rename) changes nothing any suite notices.
    """
    orchestrator = engine[0]
    events: list[str] = []
    real_open, real_fsync, real_replace = os.open, os.fsync, os.replace
    real_dir_fsync = orchestrator._fsync_directory

    def _open(*args: object, **kwargs: object) -> int:
        events.append("open")
        return real_open(*args, **kwargs)  # type: ignore[arg-type]

    def _fsync(descriptor: int) -> None:
        events.append("fsync-file")
        real_fsync(descriptor)

    def _replace(src: object, dst: object) -> None:
        events.append("replace")
        real_replace(src, dst)  # type: ignore[arg-type]

    def _dir_fsync(directory: Path) -> None:
        events.append("fsync-dir")
        real_dir_fsync(directory)

    monkeypatch.setattr(os, "open", _open)
    monkeypatch.setattr(os, "fsync", _fsync)
    monkeypatch.setattr(os, "replace", _replace)
    # The keyring write and the CAS write reach the same guarantee through two
    # different symbols (a module function and a bound method); both are recorded.
    monkeypatch.setattr(orchestrator, "_fsync_directory", _dir_fsync)
    monkeypatch.setattr(orch_mod, "_fsync_directory", _dir_fsync)

    orchestrator.execute_vertical_slice(_request(input_media), _actor())

    # The encoder publishes its own temporary inside the CAS directory (a rename
    # to a ``.partial-`` name, which needs no directory ``fsync`` because the
    # directory is fsynced once the final name exists, below).  What must hold is
    # the CAS publication itself: file ``fsync``, then the rename, then the
    # directory ``fsync`` -- contiguously, in that order.
    pattern = ("fsync-file", "replace", "fsync-dir")
    windows = [tuple(events[i : i + 3]) for i in range(len(events) - 2)]
    assert pattern in windows, events


# --------------------------------------------------------------------------- #
# Coverage: the uncovered error branches of the orchestrator.
# --------------------------------------------------------------------------- #
def test_legacy_keyring_disagreement_refuses_to_choose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A keyring file that disagrees with the legacy row is a hard error."""
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        MediaSliceConfigurationError,
    )

    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    db_path = tmp_path / "disagree.db"
    # Pre-create the database with the legacy keyring table and a key row.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE media_slice_keyring (id INTEGER PRIMARY KEY, key_hex TEXT)")
        conn.execute(
            "INSERT INTO media_slice_keyring (id, key_hex) VALUES (1, ?)",
            ("ab" * 32,),
        )
        conn.commit()
    finally:
        conn.close()
    # Write a *different* key into the keyring file before the migration runs.
    keyfile = db_path.with_name(db_path.name + ".keyring")
    keyfile.write_text("cd" * 32, encoding="utf-8")
    with pytest.raises(MediaSliceConfigurationError, match="disagree"):
        RealMediaVerticalSliceOrchestrator(db_path=db_path, cas_dir=tmp_path / "cas")


def test_claim_epoch_stale_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A CAS UPDATE that matches no row means the claim was reclaimed."""
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        ClaimEpochStaleError,
    )

    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    orchestrator = RealMediaVerticalSliceOrchestrator(
        db_path=tmp_path / "cas.db", cas_dir=tmp_path / "cas"
    )
    try:
        req = _request(tmp_path / "src.mp4", key="k1")
        # No claim exists for this idempotency key, so the CAS UPDATE matches
        # zero rows and the stale-epoch guard fires.
        with pytest.raises(ClaimEpochStaleError):
            orchestrator._record_claim_cas(req, tmp_path / "cas.bin", "sha", 1)
    finally:
        orchestrator.close()


def test_seal_phase_three_rejects_unknown_actor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seal re-verifies the actor inside the transaction; unknown = 403."""
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        ActorNotAuthorizedError,
    )

    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    orchestrator = RealMediaVerticalSliceOrchestrator(
        db_path=tmp_path / "seal.db", cas_dir=tmp_path / "cas"
    )
    try:
        with pytest.raises(ActorNotAuthorizedError, match="unknown actor"):
            orchestrator._seal_phase_three(
                _request(tmp_path / "src.mp4"),
                _actor("ghost"),
                "sha",
                object(),  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                object(),  # type: ignore[arg-type]
                None,
                "studio_admin",
                1,
            )
    finally:
        orchestrator.close()


def test_seal_phase_three_rejects_actor_with_no_render_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An actor whose DB role is not a render role is refused at the seal."""
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        ActorNotAuthorizedError,
    )

    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    orchestrator = RealMediaVerticalSliceOrchestrator(
        db_path=tmp_path / "role.db", cas_dir=tmp_path / "cas"
    )
    try:
        # Register an actor with a role that is not in ALLOWED_ROLES.
        connection = orchestrator._connection()
        try:
            connection.execute(
                "INSERT INTO media_slice_actors (actor_id, role, status) VALUES (?, ?, 'ACTIVE')",
                ("bad-role-actor", "viewer"),
            )
            connection.commit()
        finally:
            connection.close()
        # The SliceActor is constructed without a role so __post_init__ does not
        # reject it; the DB role "viewer" is not in ALLOWED_ROLES.
        with pytest.raises(ActorNotAuthorizedError, match="no render role"):
            orchestrator._seal_phase_three(
                _request(tmp_path / "src.mp4"),
                SliceActor(actor_id="bad-role-actor"),
                "sha",
                object(),  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                object(),  # type: ignore[arg-type]
                None,
                "viewer",
                1,
            )
    finally:
        orchestrator.close()
