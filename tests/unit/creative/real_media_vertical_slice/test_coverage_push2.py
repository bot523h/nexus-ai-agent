"""Second coverage push: remaining guards in the container, executor and engine."""

from __future__ import annotations

import sqlite3
import stat
import time
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import pytest
from real_media_fixtures import FRAME_RATE, synthetic_audio, synthetic_frames

from nexus_ai_agent.creative.real_media_vertical_slice import media_container_io as io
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
    RationalTime,
    decode_media,
    encode_media_container,
    encode_y4m,
    probe_and_verify_decoded_output,
)
from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
    RealMediaVerticalSliceOrchestrator,
    SliceActor,
    SliceStateError,
    VerticalSliceRequest,
    _decode_key,
    _json_safe,
    _optional_float,
)

FPS = FRAME_RATE


def test_at_sample_rejects_a_float() -> None:
    with pytest.raises(TypeError):
        RationalTime.at_sample(1.0, 48000)  # type: ignore[arg-type]


def test_write_ppm_accepts_float_pixels(tmp_path: Path) -> None:
    target = tmp_path / "f.ppm"
    io._write_ppm(target, np.zeros((2, 2, 3), dtype=np.float64))
    assert target.read_bytes().startswith(b"P6\n2 2\n255\n")


def test_y4m_token_order_and_frame_budget(tmp_path: Path) -> None:
    reordered = tmp_path / "reordered.y4m"
    reordered.write_bytes(b"YUV4MPEG2 C444p W2 H2 F25:1\nFRAME\n" + b"\x00" * 12)
    middle = tmp_path / "middle.y4m"
    middle.write_bytes(b"YUV4MPEG2 W2 C444p H2 F25:1\nFRAME\n" + b"\x00" * 12)
    unknown = tmp_path / "unknown.y4m"
    unknown.write_bytes(b"YUV4MPEG2 W2 H2 F25:1 X9 C444p\nFRAME\n" + b"\x00" * 12)
    assert decode_media(middle).frame_count == 1
    assert decode_media(reordered).frame_count == 1
    assert decode_media(unknown).frame_count == 1
    two = encode_y4m(tmp_path / "two.y4m", _frames(2), frame_rate=FPS)
    with pytest.raises(MediaResourceLimitExceededError):
        decode_media(two, limits=MediaLimits(max_frames=1))


def test_in_loop_frame_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = encode_media_container(tmp_path / "a.avi", _frames(4), frame_rate=FPS)
    monkeypatch.setattr(io, "_declared_video_seconds", lambda *args: Fraction(0, 1))
    with pytest.raises(MediaResourceLimitExceededError):
        decode_media(path, limits=MediaLimits(max_frames=2))


def test_audio_stream_with_no_frames(tmp_path: Path) -> None:
    path = tmp_path / "silent.avi"
    with av.open(str(path), "w") as output:
        video = output.add_stream("rawvideo", rate=24)
        video.width = 8
        video.height = 8
        video.pix_fmt = "rgb24"
        audio = output.add_stream("pcm_s16le", rate=48000)
        audio.layout = "stereo"
        frame = av.VideoFrame.from_ndarray(_frames(1)[0], format="rgb24")
        frame.pts = 0
        for packet in video.encode(frame):
            output.mux(packet)
        for packet in video.encode():
            output.mux(packet)
    stream = decode_media(path)
    assert stream.frame_count == 1
    assert stream.audio_sample_rate == 48000
    assert stream.audio_samples_pcm.size == 0


def test_audio_planar_converts_packed_and_planar_formats() -> None:
    for fmt, dtype in (("s16", np.int16), ("s32", np.int32), ("u8", np.uint8)):
        frame = av.AudioFrame.from_ndarray(
            np.zeros((1, 32), dtype=dtype), format=fmt, layout="stereo"
        )
        assert np.asarray(io._audio_frame_planar(frame)).shape == (2, 16)
    planar = av.AudioFrame.from_ndarray(
        np.zeros((2, 16), dtype=np.float32), format="fltp", layout="stereo"
    )
    assert io._audio_frame_planar(planar).shape == (2, 16)


def test_executor_guards() -> None:
    assert omega._audio_to_float(np.zeros(10)).shape == (10, 1)
    with pytest.raises(omega.OperationExecutionError):
        omega._audio_to_float(np.zeros((2, 2, 2)))
    assert np.array_equal(omega._normalised(np.ones(4)), np.zeros(4))
    uniform = omega._sky_mask(np.full((10, 10, 3), 0.5))
    assert uniform.shape == (10, 10)
    silent = omega._loudness_normalize(np.zeros((4800, 2)), 48000)
    assert np.array_equal(silent, np.zeros((4800, 2)))


def test_orchestrator_helpers() -> None:
    assert _optional_float(None) is None
    assert _optional_float(2) == 2.0
    with pytest.raises(TypeError):
        _optional_float("nope")
    assert _json_safe(np.float32(np.inf)) is None
    assert _json_safe({"a": [np.float32(1.5)]}) == {"a": [1.5]}
    assert len(_decode_key("z" * 32)) == 32


def _frames(count: int, height: int = 8, width: int = 8) -> np.ndarray:
    rng = np.random.default_rng(9)
    return rng.integers(0, 256, (count, height, width, 3), dtype=np.uint8)


def _engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RealMediaVerticalSliceOrchestrator:
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    orchestrator = RealMediaVerticalSliceOrchestrator(
        db_path=tmp_path / "e.db", cas_dir=tmp_path / "cas"
    )
    orchestrator.register_actor("r", "studio_admin")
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
    return encode_media_container(
        tmp_path / "s.avi",
        synthetic_frames(),
        frame_rate=FPS,
        audio_pcm=synthetic_audio(),
        audio_sample_rate=48000,
    )


def test_properties_and_in_progress_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orchestrator = _engine(tmp_path, monkeypatch)
    source = _source(tmp_path)
    assert orchestrator.db_path == tmp_path / "e.db"
    assert orchestrator.cas_dir == tmp_path / "cas"
    request = _request(source)
    connection = sqlite3.connect(orchestrator.db_path)
    try:
        # A *live* lease: the row was written moments ago and its deadline is in the
        # future, so this is genuinely "in progress" and must be refused.  (Since
        # LK-1 a row whose deadline has passed is reclaimed instead, which is what
        # test_claim_lease.py pins; the fixture has to say which case it means.)
        connection.execute(
            "INSERT INTO media_slice_claims (project_id, idempotency_key, request_sha256, "
            "status, created_at, updated_at, claim_epoch, lease_expires_ns) "
            "VALUES ('proj-a', 'k1', ?, 'IN_PROGRESS', 't', 't', 0, ?)",
            (
                orchestrator._compute_request_sha256(request),
                time.time_ns() + 10 * 60 * 1_000_000_000,
            ),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(SliceStateError):
        orchestrator.execute_vertical_slice(request, SliceActor("r", "studio_admin"))
    orchestrator.close()


def test_completed_claim_without_passport_is_a_state_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orchestrator = _engine(tmp_path, monkeypatch)
    source = _source(tmp_path)
    orchestrator.execute_vertical_slice(_request(source), SliceActor("r", "studio_admin"))
    connection = sqlite3.connect(orchestrator.db_path)
    try:
        connection.execute("DELETE FROM media_slice_passports")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(SliceStateError):
        orchestrator.execute_vertical_slice(_request(source), SliceActor("r", "studio_admin"))
    orchestrator.close()


def test_load_passport_and_valid_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orchestrator = _engine(tmp_path, monkeypatch)
    source = _source(tmp_path)
    first = orchestrator.execute_vertical_slice(
        _request(source, "k1"), SliceActor("r", "studio_admin")
    )
    second = orchestrator.execute_vertical_slice(
        _request(source, "k2"), SliceActor("r", "studio_admin")
    )
    assert orchestrator.load_passport("proj-a", "k1").sha256() == first.passport.sha256()  # type: ignore[union-attr]
    audit = orchestrator.verify_full_media_passport("proj-a", "k2")
    assert audit.valid
    assert second.passport.prev_passport_sha256 == first.passport.sha256()
    orchestrator.close()


def test_probe_failure_cleans_the_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orchestrator = _engine(tmp_path, monkeypatch)
    source = _source(tmp_path)
    real_probe = probe_and_verify_decoded_output

    def failed_probe(*args: object, **kwargs: object) -> object:
        return replace(real_probe(*args, **kwargs), verified=False)  # type: ignore[arg-type]

    monkeypatch.setattr(orch_mod, "probe_and_verify_decoded_output", failed_probe)
    with pytest.raises(MediaDecodeError):
        orchestrator.execute_vertical_slice(_request(source), SliceActor("r", "studio_admin"))
    connection = sqlite3.connect(orchestrator.db_path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM media_slice_claims").fetchone()[0] == 0
    finally:
        connection.close()
    assert list((tmp_path / "cas").iterdir()) == []
    orchestrator.close()


def test_non_regular_cas_entry_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orchestrator = _engine(tmp_path, monkeypatch)
    source = _source(tmp_path)
    monkeypatch.setattr(orch_mod, "_is_regular_file", lambda info: False)
    with pytest.raises(MediaDecodeError):
        orchestrator.execute_vertical_slice(_request(source), SliceActor("r", "studio_admin"))
    monkeypatch.setattr(orch_mod, "_is_regular_file", lambda info: stat.S_ISREG(info.st_mode))
    orchestrator.gc_unreferenced_cas_blobs()
    assert list((tmp_path / "cas").iterdir()) == []
    orchestrator.close()


def test_actor_with_a_disallowed_stored_role_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orchestrator = _engine(tmp_path, monkeypatch)
    source = _source(tmp_path)
    connection = sqlite3.connect(orchestrator.db_path)
    try:
        connection.execute("UPDATE media_slice_actors SET role = 'viewer' WHERE actor_id = 'r'")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(orch_mod.ActorNotAuthorizedError):
        orchestrator.execute_vertical_slice(_request(source), SliceActor("r", "studio_admin"))
    orchestrator.close()


def test_gc_skips_hidden_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orchestrator = _engine(tmp_path, monkeypatch)
    hidden = tmp_path / "cas" / ".partial-abc.avi"
    hidden.write_bytes(b"x")
    assert orchestrator.gc_unreferenced_cas_blobs() == 0
    assert hidden.exists()
    orchestrator.close()
