"""Semantic hardening of the workbench vertical slice (PR #378 audit).

These tests attack the three defects the architecture audit raised:

1. a *shallow* idempotency digest that hashed only ``clip_ids`` — moving,
   trimming, re-sourcing or re-fading ``clip-01`` replayed as an identical
   request instead of raising :class:`IdempotencyConflictError`;
2. a *simulated* ``render_verify`` / ``passport_seal`` that hashed names
   instead of rendering, storing, re-reading and measuring a real artifact and
   sealing a chained Merkle/HMAC passport;
3. an unproven coverage floor and an unproven mutant for the clip fingerprint.

Every assertion below is about the shipped behaviour: the delivered artifact is
on disk, its digest is its content address, the metrics are measured from the
bytes that came back from disk, and the passport chain verifies.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import pytest

from nexus_ai_agent.creative.studio_workbench import workbench_orchestrator as mod
from nexus_ai_agent.creative.studio_workbench.timeline_calculus import (
    CrossfadeLaw,
    RationalTime,
    RationalTimeline,
    RationalTimeSpan,
    TimelineClip,
    TrackKind,
)
from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
    GENESIS_PASSPORT_SHA256,
    PIPELINE_STAGES,
    RENDER_SOURCE_MODE_REAL,
    RENDER_SOURCE_MODE_SYNTHETIC,
    Actor,
    ArtifactIntegrityError,
    ArtifactPassport,
    IdempotencyConflictError,
    MediaDecodeError,
    SealRejectedError,
    WorkbenchOrchestrator,
    WorkbenchValidationError,
    _build_manifest,
    _canonical_clip_fingerprint,
    _canonical_value,
    _container_shape,
    _decode_container,
    _encode_container,
    _fade_weight,
    _frame_window,
    _plan_canvas,
    _plan_rational,
    _render_clip,
    _render_clips,
    _RenderClip,
    _resolve_render_frames,
    _sample_window,
    _samples_per_frame,
    _strict_float,
    _synthesize_audio,
    _synthesize_frames,
    canonical_hash,
    rfc6962_merkle_root,
)

KEY = "stage5-hardening-signing-key-0123456789"
#: A second, equally high-entropy key: ``b"x" * 32`` is now refused precisely
#: because a single repeated byte is not a secret.
OTHER_KEY = bytes(range(32, 64))


def _clip(
    clip_id: str,
    start: Fraction = Fraction(0),
    duration: Fraction = Fraction(2),
    *,
    fade_in: Fraction = Fraction(0),
    fade_out: Fraction = Fraction(0),
    asset_id: str | None = None,
    digest: str | None = None,
) -> TimelineClip:
    return TimelineClip(
        clip_id=clip_id,
        asset_id=asset_id or f"asset-{clip_id}",
        track_kind=TrackKind.VIDEO,
        source_span=RationalTimeSpan(
            RationalTime(Fraction(0), Fraction(24)), RationalTime(duration * 24, Fraction(24))
        ),
        timeline_start=RationalTime(start * 24, Fraction(24)),
        audio_offset_j_l=RationalTime(Fraction(0), Fraction(24)),
        fade_in=RationalTime(fade_in * 24, Fraction(24)),
        fade_out=RationalTime(fade_out * 24, Fraction(24)),
        crossfade_law=CrossfadeLaw.LINEAR_AMPLITUDE,
        sha256_digest=digest or hashlib.sha256(clip_id.encode()).hexdigest(),
    )


@pytest.fixture()
def orchestrator(tmp_path: Path) -> WorkbenchOrchestrator:
    made = WorkbenchOrchestrator(tmp_path / "ledger.db", cas_dir=tmp_path / "cas", signing_key=KEY)
    yield made  # type: ignore[misc]
    made.close()


# --------------------------------------------------------------------------- #
# DEFECT 1 — content-addressed idempotency and revision pinning
# --------------------------------------------------------------------------- #
class TestContentAddressedIdempotency:
    def test_idempotency_conflict_when_same_clip_id_moves(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        orchestrator.execute_vertical_slice(
            "proj-1", {"steps": 3}, (_clip("clip-01", Fraction(0)),), "idem-clip-move-1"
        )
        moved = _clip("clip-01", Fraction(1, 2))
        with pytest.raises(IdempotencyConflictError, match="different timeline manifest"):
            orchestrator.execute_vertical_slice(
                "proj-1", {"steps": 3}, (moved,), "idem-clip-move-1"
            )

    def test_idempotency_conflict_when_same_clip_id_trims(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        orchestrator.execute_vertical_slice("p", {}, (_clip("clip-01"),), "key")
        trimmed = _clip("clip-01", Fraction(0), Fraction(3, 2))
        with pytest.raises(IdempotencyConflictError):
            orchestrator.execute_vertical_slice("p", {}, (trimmed,), "key")

    def test_idempotency_conflict_when_same_clip_id_resources(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        orchestrator.execute_vertical_slice("p", {}, (_clip("clip-01"),), "key")
        re_sourced = _clip("clip-01", asset_id="other-asset", digest="f" * 64)
        with pytest.raises(IdempotencyConflictError):
            orchestrator.execute_vertical_slice("p", {}, (re_sourced,), "key")

    def test_idempotency_conflict_when_same_clip_id_re_fades(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        orchestrator.execute_vertical_slice("p", {}, (_clip("clip-01"),), "key")
        faded = _clip("clip-01", fade_in=Fraction(1, 2))
        with pytest.raises(IdempotencyConflictError):
            orchestrator.execute_vertical_slice("p", {}, (faded,), "key")

    def test_idempotency_conflict_when_render_options_change(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        # A frame budget below the timeline's own length is refused outright (no
        # silent truncation), so the two options compared here both cover it.
        orchestrator.execute_vertical_slice("p", {"frames": 48}, (_clip("clip-01"),), "key")
        with pytest.raises(IdempotencyConflictError):
            orchestrator.execute_vertical_slice("p", {"frames": 49}, (_clip("clip-01"),), "key")

    def test_idempotency_conflict_when_canvas_or_rate_change(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        orchestrator.execute_vertical_slice("p", {"resolution": [16, 9]}, (_clip("c"),), "key")
        for plan in ({"resolution": [32, 18]}, {"frame_rate": 25}, {"audio_sample_rate": 44100}):
            with pytest.raises(IdempotencyConflictError):
                orchestrator.execute_vertical_slice("p", plan, (_clip("c"),), "key")

    def test_idempotent_replay_is_flagged_and_stable(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        first = orchestrator.execute_vertical_slice("p", {"a": 1}, (_clip("c1"),), "key")
        second = orchestrator.execute_vertical_slice("p", {"a": 1}, (_clip("c1"),), "key")
        assert second.idempotent_replay is True
        assert first.idempotent_replay is False
        assert second.passport == first.passport
        assert second.rendered_artifact_sha256 == first.rendered_artifact_sha256

    def test_actor_is_part_of_the_request_digest(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "key", actor=Actor("alice"))
        with pytest.raises(IdempotencyConflictError):
            orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "key", actor=Actor("bob"))

    def test_keys_are_scoped_per_project(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        first = orchestrator.execute_vertical_slice("p1", {}, (_clip("c1"),), "shared-key")
        second = orchestrator.execute_vertical_slice("p2", {}, (_clip("c1"),), "shared-key")
        assert first.project_id != second.project_id
        assert orchestrator.get_report("shared-key", "p1") == first
        with pytest.raises(ValueError, match="several projects"):
            orchestrator.get_report("shared-key")

    def test_revision_pin_binds_manifest_and_parent(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        first = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k1")
        second = orchestrator.execute_vertical_slice("p", {}, (_clip("c1", Fraction(1)),), "k2")
        assert first.revision_pin != second.revision_pin
        assert second.parent_revision_id == first.revision_pin
        assert first.parent_revision_id == GENESIS_PASSPORT_SHA256
        assert second.timeline_manifest_sha256 != first.timeline_manifest_sha256
        # The pin is a function of the manifest digest, not of the clip ids.
        expected = canonical_hash(
            {
                "parent_revision_id": first.revision_pin,
                "plan_digest": canonical_hash({}),
                "project_id": "p",
                "timeline_manifest_sha256": second.timeline_manifest_sha256,
            }
        )
        assert second.revision_pin == expected

    def test_replay_does_not_advance_the_chain(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        first = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k1")
        orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k1")
        third = orchestrator.execute_vertical_slice("p", {}, (_clip("c2"),), "k2")
        assert third.passport.prev_passport_sha256 == first.passport.sha256()

    def test_argument_validation(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(TypeError, match="clips must be"):
            orchestrator.execute_vertical_slice("p", {}, "not-clips", "k")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="actor must be an Actor"):
            orchestrator.execute_vertical_slice("p", {}, (), "k", actor="alice")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="non-empty string"):
            orchestrator.get_report("")


# --------------------------------------------------------------------------- #
# DEFECT 1 — the canonical clip fingerprint itself
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _StubClip:
    """A duck-typed clip carrying every fingerprintable attribute."""

    clip_id: str
    asset_id: str = "asset-1"
    sha256_digest: str = "a" * 64
    track_kind: TrackKind = TrackKind.VIDEO
    track_id: str = "v1"
    track_index: int = 0
    timeline_in: RationalTime = RationalTime(Fraction(0), Fraction(24))
    timeline_out: RationalTime = RationalTime(Fraction(48), Fraction(24))
    duration: RationalTime = RationalTime(Fraction(48), Fraction(24))
    source_in: Fraction = Fraction(3, 2)
    source_out: Fraction = Fraction(7, 2)
    playback_rate: Fraction = Fraction(1)
    fade_in: Fraction = Fraction(1, 24)
    fade_out: Fraction = Fraction(1, 12)
    gain_db: float = -3.0
    opacity: float = 0.8
    transform: tuple[float, ...] = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    effects: tuple[str, ...] = ("blur", "grade")
    metadata: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({"camera": "A", "take": 2})
    )


class TestCanonicalClipFingerprint:
    def test_every_semantic_property_is_spelled_exactly(self) -> None:
        fingerprint = _canonical_clip_fingerprint(_StubClip("clip-01"))
        assert fingerprint["clip_id"] == "clip-01"
        assert fingerprint["asset_sha256"] == "a" * 64
        assert fingerprint["track_kind"] == "video"
        assert fingerprint["track_id"] == "v1"
        assert fingerprint["track_index"] == 0
        # Rational time is exact text, never a float.
        assert fingerprint["timeline_in"] == "0/1"
        assert fingerprint["timeline_out"] == "2/1"
        assert fingerprint["duration"] == "2/1"
        assert fingerprint["source_in"] == "3/2"
        assert fingerprint["source_out"] == "7/2"
        assert fingerprint["playback_rate"] == "1/1"
        assert fingerprint["fade_in"] == "1/24"
        assert fingerprint["fade_out"] == "1/12"
        assert fingerprint["gain_db"] == -3.0
        assert fingerprint["opacity"] == 0.8
        assert fingerprint["transform"] == [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
        assert fingerprint["effects"] == ["blur", "grade"]
        assert fingerprint["metadata"] == {"camera": "A", "take": 2}

    def test_effect_order_changes_the_digest_but_metadata_order_does_not(self) -> None:
        # Effect application order is not commutative (blur-then-grade tints a
        # sharp image; grade-then-blur blurs a graded one), so the sequence is
        # part of the request.  Metadata is a set of facts, so its key order is
        # not.
        forward = _canonical_clip_fingerprint(
            _StubClip("c", effects=("blur", "grade"), metadata=MappingProxyType({"a": 1, "b": 2}))
        )
        backward = _canonical_clip_fingerprint(
            _StubClip("c", effects=("grade", "blur"), metadata=MappingProxyType({"b": 2, "a": 1}))
        )
        assert canonical_hash(forward) != canonical_hash(backward)
        assert forward["effects"] == ["blur", "grade"]
        assert backward["effects"] == ["grade", "blur"]
        assert forward["metadata"] == backward["metadata"]
        reordered_metadata = _canonical_clip_fingerprint(
            _StubClip("c", effects=("blur", "grade"), metadata=MappingProxyType({"b": 2, "a": 1}))
        )
        assert canonical_hash(forward) == canonical_hash(reordered_metadata)

    def test_any_single_attribute_change_moves_the_digest(self) -> None:
        baseline = canonical_hash(_canonical_clip_fingerprint(_StubClip("c")))
        variants = (
            _StubClip("c", timeline_in=RationalTime(Fraction(24), Fraction(24))),
            _StubClip("c", duration=RationalTime(Fraction(24), Fraction(24))),
            _StubClip("c", source_in=Fraction(0)),
            _StubClip("c", playback_rate=Fraction(2)),
            _StubClip("c", fade_in=Fraction(0)),
            _StubClip("c", gain_db=0.0),
            _StubClip("c", opacity=1.0),
            _StubClip("c", track_kind=TrackKind.AUDIO),
            _StubClip("c", track_index=1),
            _StubClip("c", effects=("blur",)),
            _StubClip("c", metadata=MappingProxyType({"camera": "B"})),
        )
        digests = {canonical_hash(_canonical_clip_fingerprint(variant)) for variant in variants}
        assert len(digests) == len(variants)
        assert baseline not in digests

    def test_timeline_clip_uses_span_derived_source_bounds(self) -> None:
        fingerprint = _canonical_clip_fingerprint(_clip("c1", Fraction(1), Fraction(2)))
        assert fingerprint["source_in"] == "0/1"
        assert fingerprint["source_out"] == "2/1"
        assert fingerprint["timeline_in"] == "1/1"
        assert fingerprint["timeline_out"] == "3/1"
        assert fingerprint["duration"] == "2/1"
        assert fingerprint["asset_id"] == "asset-c1"

    def test_missing_clip_id_is_refused(self) -> None:
        with pytest.raises(TypeError, match="non-empty string clip_id"):
            _canonical_clip_fingerprint(object())

    def test_float_and_bool_media_time_are_refused(self) -> None:
        class FloatClip:
            clip_id = "c"
            timeline_in: float = 0.5

        class BoolClip:
            clip_id = "c"
            timeline_in: bool = True

        with pytest.raises(TypeError, match="exact rational time"):
            _canonical_clip_fingerprint(FloatClip())
        with pytest.raises(TypeError, match="exact rational time"):
            _canonical_clip_fingerprint(BoolClip())

    def test_non_finite_float_and_foreign_types_are_refused(self) -> None:
        with pytest.raises(ValueError, match="must be finite"):
            _canonical_value(float("nan"), "gain_db")
        with pytest.raises(TypeError, match="not canonically serializable"):
            _canonical_value(object(), "effects")

    def test_foreign_rational_types_are_refused(self) -> None:
        with pytest.raises(TypeError, match="must be exact rational time"):
            mod._exact_rational_text("1/2", "timeline_in")

    def test_freeze_is_deep_and_total(self) -> None:
        frozen = mod._freeze({"a": [1, {"b": 2}]})
        assert isinstance(frozen, MappingProxyType)
        assert frozen["a"] == (1, MappingProxyType({"b": 2}))
        assert mod._freeze(7) == 7

    def test_canonical_value_handles_enums_sets_and_rationals(self) -> None:
        assert _canonical_value(TrackKind.AUDIO, "k") == "audio"
        assert _canonical_value({"b"}, "s") == ["b"]
        assert _canonical_value(Fraction(1, 3), "f") == "1/3"
        assert _canonical_value(3, "i") == 3
        assert _canonical_value(None, "n") is None
        assert _canonical_value(True, "b") is True
        times = RationalTime(Fraction(60), Fraction(24))
        assert _canonical_value(times, "t") == "5/2"


# --------------------------------------------------------------------------- #
# DEFECT 2 — real render, real verification
# --------------------------------------------------------------------------- #
class TestRealRenderPipeline:
    def test_vertical_slice_produces_a_real_cas_artifact(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        artifact = orchestrator.cas_path_for(report.rendered_artifact_sha256)
        assert artifact.is_file()
        blob = artifact.read_bytes()
        assert hashlib.sha256(blob).hexdigest() == report.rendered_artifact_sha256
        assert len(blob) == report.rendered_byte_size
        header, frames, audio = _decode_container(blob)
        assert header["version"] == 1
        assert frames.shape == (48, 54, 96, 3)
        assert audio.shape == (96000, 2)
        assert frames.any() and audio.any()

    def test_metrics_are_measured_from_the_stored_bytes(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        metrics = report.render_verification
        assert metrics.frame_count == 48
        assert metrics.width == 96 and metrics.height == 54
        assert metrics.audio_sample_count == 96000
        assert metrics.psnr_db > 40.0
        assert 0.0 < metrics.ssim <= 1.0
        assert metrics.mean_delta_e00 < 2.0
        assert metrics.max_delta_e00 >= metrics.mean_delta_e00
        assert metrics.gamut_status == "pass"
        assert metrics.gamut_out_of_gamut_fraction == 0.0
        assert 0.0 < metrics.luma_mean < 1.0
        assert metrics.luma_max >= metrics.luma_mean
        assert 0 <= metrics.luma_peak_bin < 256
        assert -70.0 < metrics.lufs < 0.0
        assert metrics.true_peak_dbtp < 0.0
        assert metrics.spectral_centroid_hz > 0.0
        assert metrics.quality_ok is True
        assert report.is_valid is True and report.decision == "accept"

    def test_render_is_deterministic_across_orchestrators(self, tmp_path: Path) -> None:
        first = WorkbenchOrchestrator(tmp_path / "a.db", cas_dir=tmp_path / "a", signing_key=KEY)
        second = WorkbenchOrchestrator(tmp_path / "b.db", cas_dir=tmp_path / "b", signing_key=KEY)
        try:
            left = first.execute_vertical_slice(
                "p", {}, (_clip("c1"), _clip("c2", Fraction(2))), "k"
            )
            right = second.execute_vertical_slice(
                "p", {}, (_clip("c1"), _clip("c2", Fraction(2))), "k"
            )
            assert left.rendered_artifact_sha256 == right.rendered_artifact_sha256
            assert left.timeline_manifest_sha256 == right.timeline_manifest_sha256
            assert left.revision_pin == right.revision_pin
            assert left.render_verification == right.render_verification
        finally:
            first.close()
            second.close()

    def test_quality_gate_rejects_a_degraded_render(
        self, orchestrator, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        from nexus_ai_agent.creative.studio_workbench import revision_comparator

        real = revision_comparator.compute_visual_revision_delta

        def degraded(reference: np.ndarray, candidate: np.ndarray):  # type: ignore[no-untyped-def]
            delta = real(reference, candidate)
            return type(delta)(
                psnr_db=12.0,
                ssim=0.5,
                mean_delta_e00=9.0,
                max_delta_e00=12.0,
                mse=delta.mse,
            )

        monkeypatch.setattr(revision_comparator, "compute_visual_revision_delta", degraded)
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        assert report.render_verification.quality_ok is False
        assert report.is_valid is False
        assert report.decision == "reject"
        # The artifact is still stored and measured: a rejection is evidence.
        assert orchestrator.cas_path_for(report.rendered_artifact_sha256).is_file()

    def test_identical_and_silent_render_uses_strict_json_sentinels(
        self, orchestrator, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        from nexus_ai_agent.creative.studio_workbench import revision_comparator

        real_visual = revision_comparator.compute_visual_revision_delta
        real_audio = revision_comparator.compute_audio_revision_delta

        def identical(reference: np.ndarray, candidate: np.ndarray):  # type: ignore[no-untyped-def]
            delta = real_visual(reference, candidate)
            return type(delta)(
                psnr_db=float("inf"),
                ssim=1.0,
                mean_delta_e00=0.0,
                max_delta_e00=0.0,
                mse=delta.mse,
            )

        def silent(reference: np.ndarray, candidate: np.ndarray, rate: float):  # type: ignore[no-untyped-def]
            delta = real_audio(reference, candidate, rate)
            return type(delta)(
                ref_lufs=float("-inf"),
                cand_lufs=float("-inf"),
                lufs_delta=0.0,
                ref_true_peak_dbtp=float("-inf"),
                cand_true_peak_dbtp=float("-inf"),
                true_peak_delta=0.0,
                ref_centroid_hz=0.0,
                cand_centroid_hz=0.0,
                centroid_shift_hz=0.0,
            )

        monkeypatch.setattr(revision_comparator, "compute_visual_revision_delta", identical)
        monkeypatch.setattr(revision_comparator, "compute_audio_revision_delta", silent)
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        metrics = report.render_verification
        assert metrics.psnr_db == mod.IDENTICAL_PSNR_DB
        assert metrics.max_delta_e00 == 0.0
        assert metrics.lufs == mod.SILENCE_LOUDNESS
        assert metrics.true_peak_dbtp == mod.SILENCE_LOUDNESS
        assert metrics.quality_ok is True
        # Strict JSON: the receipt round-trips without Infinity.
        payload = json.dumps(metrics.to_payload(), allow_nan=False)
        assert "Infinity" not in payload

    def test_container_round_trip_and_shape_validation(self) -> None:
        frames = np.arange(2 * 2 * 2 * 3, dtype=np.uint8).reshape((2, 2, 2, 3))
        audio = np.array([[0.5, -0.5], [0.25, 0.0]], dtype=np.float64)
        header = {
            "channels": 2,
            "frames": 2,
            "height": 2,
            "samples_per_channel": 2,
            "version": 1,
            "width": 2,
        }
        blob = _encode_container(header, frames, audio)
        decoded_header, decoded_frames, decoded_audio = _decode_container(blob)
        assert decoded_header == dict(header)
        assert decoded_frames.tolist() == frames.tolist()
        assert decoded_audio.tolist() == [
            [int(round(0.5 * 32767.0)), int(round(-0.5 * 32767.0))],
            [int(round(0.25 * 32767.0)), 0],
        ]

    def test_container_refuses_every_malformed_artifact(self) -> None:
        good = _encode_container(
            {"channels": 2, "frames": 1, "height": 1, "samples_per_channel": 1, "width": 1},
            np.zeros((1, 1, 1, 3), dtype=np.uint8),
            np.zeros((1, 2), dtype=np.float64),
        )
        with pytest.raises(ArtifactIntegrityError, match="not a workbench container"):
            _decode_container(b"not-a-container")
        with pytest.raises(ArtifactIntegrityError, match="missing its header length"):
            _decode_container(mod._CONTAINER_MAGIC + b"\x00\x00")
        with pytest.raises(ArtifactIntegrityError, match="not canonical JSON"):
            _decode_container(mod._CONTAINER_MAGIC + (4).to_bytes(8, "big") + b"{oops")
        with pytest.raises(ArtifactIntegrityError, match="not an object"):
            _decode_container(mod._CONTAINER_MAGIC + (2).to_bytes(8, "big") + b"[]")
        with pytest.raises(ArtifactIntegrityError, match="does not match its header"):
            _decode_container(good[:-1])
        with pytest.raises(ArtifactIntegrityError, match="not a positive int"):
            _container_shape(
                {"channels": 2, "frames": 1, "height": True, "samples_per_channel": 1, "width": 1}
            )

    def test_cas_refuses_a_tampered_entry(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        artifact = orchestrator.cas_path_for(report.rendered_artifact_sha256)
        artifact.write_bytes(b"tampered")
        with pytest.raises(ArtifactIntegrityError, match="does not match its content address"):
            orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k2")

    def test_cas_refuses_a_symlinked_entry(self, tmp_path: Path) -> None:
        made = WorkbenchOrchestrator(tmp_path / "l.db", cas_dir=tmp_path / "cas", signing_key=KEY)
        try:
            digest = "b" * 64
            target = tmp_path / "elsewhere.bin"
            target.write_bytes(b"payload")
            # ``cas_path_for`` creates the directory, then the entry is a symlink.
            os.symlink(target, made.cas_path_for(digest))
            with pytest.raises(ArtifactIntegrityError, match="not a regular file"):
                made._store_artifact(digest, b"payload")
        finally:
            made.close()

    def test_cas_directory_symlink_is_refused(self, tmp_path: Path) -> None:
        real = tmp_path / "real-cas"
        real.mkdir()
        link = tmp_path / "cas-link"
        os.symlink(real, link)
        made = WorkbenchOrchestrator(tmp_path / "l.db", cas_dir=link, signing_key=KEY)
        try:
            with pytest.raises(ArtifactIntegrityError, match="must not be a symlink"):
                made.cas_path_for("c" * 64)
        finally:
            made.close()
        assert made._cas_dir is not None

    def test_cas_digest_validation(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        for bad in ("", "abc", "g" * 64, "A" * 64):
            with pytest.raises(ValueError, match="64 lowercase hex"):
                orchestrator.cas_path_for(bad)

    def test_failed_write_leaves_no_temporary_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        made = WorkbenchOrchestrator(tmp_path / "l.db", cas_dir=tmp_path / "cas", signing_key=KEY)
        try:

            def boom(*args: object, **kwargs: object) -> None:
                raise OSError("disk full")

            monkeypatch.setattr(os, "fsync", boom)
            with pytest.raises(OSError, match="disk full"):
                made._store_artifact("d" * 64, b"payload")
            leftovers = list((tmp_path / "cas").glob(".workbench-*"))
            assert leftovers == []
        finally:
            made.close()

    def test_stored_bytes_are_re_read_and_re_verified(
        self, orchestrator, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # type: ignore[no-untyped-def]
        def corrupt(digest: str, payload: bytes) -> Path:
            path = orchestrator.cas_path_for(digest)
            path.write_bytes(b"corrupted-after-store")
            return path

        monkeypatch.setattr(orchestrator, "_store_artifact", corrupt)
        with pytest.raises(ArtifactIntegrityError, match="no longer matches its content address"):
            orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")


class TestRenderSynthesis:
    def test_frame_and_sample_windows_are_exact_at_boundaries(self) -> None:
        clip = _render_clip({"duration": "2/24", "timeline_in": "1/24", "asset_sha256": "a" * 64})
        assert _frame_window(clip, Fraction(24), 6) == (1, 3)
        assert _frame_window(clip, Fraction(24), 2) == (1, 2)
        assert _sample_window(clip, Fraction(48000), 100000) == (2000, 6000)
        assert _sample_window(clip, Fraction(48000), 3000) == (2000, 3000)
        # A start that is not on the frame grid lands on the frame that contains it.
        fractional = _render_clip(
            {"duration": "1/12", "timeline_in": "7/24", "asset_sha256": "a" * 64}
        )
        assert _frame_window(fractional, Fraction(24), 12) == (7, 9)

    def test_fade_weight_is_exact(self) -> None:
        clip = _RenderClip(
            start=Fraction(0),
            duration=Fraction(1),
            fade_in=Fraction(1, 4),
            fade_out=Fraction(1, 4),
            gain=1.0,
            tone_hz=200.0,
            tint=(0.5, 0.5, 0.5),
        )
        assert _fade_weight(clip, Fraction(0)) == 0.0
        assert _fade_weight(clip, Fraction(1, 8)) == 0.5
        assert _fade_weight(clip, Fraction(1, 2)) == 1.0
        assert _fade_weight(clip, Fraction(7, 8)) == 0.5
        # A gain multiplies the whole envelope, including the fades.
        louder = _RenderClip(
            start=Fraction(0),
            duration=Fraction(1),
            fade_in=Fraction(0),
            fade_out=Fraction(0),
            gain=2.0,
            tone_hz=200.0,
            tint=(0.5, 0.5, 0.5),
        )
        assert _fade_weight(louder, Fraction(1, 2)) == 2.0

    def test_synthesized_frame_is_the_analytic_layer(self) -> None:
        clip = _RenderClip(
            start=Fraction(0),
            duration=Fraction(1),
            fade_in=Fraction(0),
            fade_out=Fraction(0),
            gain=1.0,
            tone_hz=200.0,
            tint=(0.5, 0.4, 0.2),
        )
        frames = _synthesize_frames((clip,), width=1, height=1, frame_rate=Fraction(24), frames=2)
        # At (0, 0): xx = 0, yy = 0, so r = 0.35*tint_r, g = 0.35*tint_g and
        # b = (0.35 + 0.65*1)*tint_b -- the blue ramp is inverted in x.
        assert frames.shape == (2, 1, 1, 3)
        np.testing.assert_allclose(frames[0, 0, 0], [0.35 * 0.5, 0.35 * 0.4, 1.0 * 0.2])
        np.testing.assert_allclose(frames[1, 0, 0], frames[0, 0, 0])

    def test_fades_shape_the_frames(self) -> None:
        clip = _RenderClip(
            start=Fraction(0),
            duration=Fraction(6, 24),
            fade_in=Fraction(2, 24),
            fade_out=Fraction(2, 24),
            gain=1.0,
            tone_hz=200.0,
            tint=(1.0, 1.0, 1.0),
        )
        frames = _synthesize_frames((clip,), width=1, height=1, frame_rate=Fraction(24), frames=6)
        red = frames[:, 0, 0, 0]
        # Offsets 0..5 frames: the 2-frame fade-in ramps 0 -> 1/2 -> 1 and the
        # 2-frame fade-out ramps 1 -> 1/2 on the last frame only.
        np.testing.assert_allclose(red, [0.0, 0.175, 0.35, 0.35, 0.35, 0.175])

    def test_audio_fades_reach_silence_at_the_edges(self) -> None:
        clips = _render_clips(
            _build_manifest(
                "p",
                {"resolution": [2, 2], "frames": 2},
                (
                    _clip(
                        "c1",
                        duration=Fraction(2, 24),
                        fade_in=Fraction(1, 24),
                        fade_out=Fraction(1, 24),
                    ),
                ),
            )
        )
        audio = _synthesize_audio(
            clips, sample_rate=Fraction(48000), frame_rate=Fraction(24), frames=2
        )
        assert audio[0, 0] == 0.0
        assert abs(audio[-1, 0]) < 1e-3
        assert np.abs(audio).max() > 0.1

    def test_audio_is_stereo_and_deterministic(self) -> None:
        clips = _render_clips(
            _build_manifest(
                "p",
                {"resolution": [2, 2], "frames": 2},
                (_clip("c1", fade_in=Fraction(1, 24)),),
            )
        )
        first = _synthesize_audio(
            clips, sample_rate=Fraction(48000), frame_rate=Fraction(24), frames=2
        )
        second = _synthesize_audio(
            clips, sample_rate=Fraction(48000), frame_rate=Fraction(24), frames=2
        )
        assert first.shape == (4000, 2)
        assert np.array_equal(first, second)
        assert not np.array_equal(first[:, 0], first[:, 1])
        assert _samples_per_frame(Fraction(48), Fraction(24)) == 2
        assert _samples_per_frame(Fraction(1), Fraction(24)) == 1

    def test_clips_outside_the_render_window_are_silent(self) -> None:
        clips = _render_clips(
            _build_manifest(
                "p", {"resolution": [2, 2], "frames": 1}, (_clip("late", Fraction(10)),)
            )
        )
        frames = _synthesize_frames(clips, width=2, height=2, frame_rate=Fraction(24), frames=1)
        audio = _synthesize_audio(
            clips, sample_rate=Fraction(48000), frame_rate=Fraction(24), frames=1
        )
        assert not frames.any()
        assert not audio.any()

    def test_zero_duration_clips_are_not_rendered(self) -> None:
        manifest = mod.TimelineManifest(
            project_id="p",
            clip_fingerprints=(
                MappingProxyType({"clip_id": "z", "duration": "0/1", "timeline_in": "0/1"}),
            ),
            frame_rate="24/1",
            audio_sample_rate="48000/1",
            canvas_width=2,
            canvas_height=2,
        )
        assert _render_clips(manifest) == ()

    def test_asset_digest_drives_the_tint(self) -> None:
        left = _render_clip({"asset_sha256": "a" * 64})
        right = _render_clip({"asset_sha256": "b" * 64})
        assert left.tint != right.tint
        assert all(0.35 <= channel <= 0.95 for channel in left.tint)
        assert 180.0 <= left.tone_hz < 324.0
        # A missing digest is still deterministic.
        assert _render_clip({}).tint == _render_clip({"asset_sha256": "None"}).tint

    def test_gain_db_is_applied(self) -> None:
        boosted = _render_clip({"gain_db": 6.0})
        assert boosted.gain == pytest.approx(10.0**0.3)


class TestPlanAndManifest:
    def test_defaults(self) -> None:
        manifest = _build_manifest("p", {}, (_clip("c1"),))
        assert manifest.frame_rate == "24/1"
        assert manifest.audio_sample_rate == "48000/1"
        assert (manifest.canvas_width, manifest.canvas_height) == (96, 54)
        assert _resolve_render_frames({}, Fraction(1, 4), Fraction(24)) == 6
        assert manifest.sha256() == manifest.sha256()
        assert manifest.payload()["clips"][0]["clip_id"] == "c1"

    def test_overrides_and_forms(self) -> None:
        assert _plan_canvas({"resolution": [32, 18]}) == (32, 18)
        assert _plan_canvas({"resolution": (32, 18)}) == (32, 18)
        assert _plan_canvas({"resolution": {"width": 32, "height": 18}}) == (32, 18)
        assert _resolve_render_frames({"frames": 8}, Fraction(1, 4), Fraction(24)) == 8
        assert _plan_rational({"frame_rate": Fraction(25)}, "frame_rate", Fraction(24)) == "25/1"

    def test_invalid_plans_fail_closed(self) -> None:
        with pytest.raises(TypeError, match=r"plan.resolution must be"):
            _plan_canvas({"resolution": "1920x1080"})
        with pytest.raises(TypeError, match=r"plan.resolution\[0\] must be an int"):
            _plan_canvas({"resolution": [True, 18]})
        with pytest.raises(ValueError, match=r"plan.resolution\[1\] must be > 0"):
            _plan_canvas({"resolution": [32, 0]})
        with pytest.raises(ValueError, match=r"plan.frames must be > 0"):
            _resolve_render_frames({"frames": 0}, Fraction(1, 4), Fraction(24))
        with pytest.raises(ValueError, match=r"plan.frame_rate must be > 0"):
            _plan_rational({"frame_rate": -1}, "frame_rate", Fraction(24))
        with pytest.raises(TypeError, match="exact rational time"):
            _plan_rational({"frame_rate": 23.976}, "frame_rate", Fraction(24))

    def test_manifest_is_deeply_immutable(self) -> None:
        manifest = _build_manifest("p", {}, (_clip("c1"),))
        fingerprint = manifest.clip_fingerprints[0]
        with pytest.raises(TypeError):
            fingerprint["clip_id"] = "tampered"  # type: ignore[index]


# --------------------------------------------------------------------------- #
# DEFECT 2 — the chained passport
# --------------------------------------------------------------------------- #
class TestChainedPassport:
    def test_passport_binds_every_digest(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        passport = report.passport
        assert passport.project_id == "p"
        assert passport.revision_pin == report.revision_pin
        assert passport.timeline_manifest_sha256 == report.timeline_manifest_sha256
        assert passport.rendered_artifact_sha256 == report.rendered_artifact_sha256
        assert passport.render_verification_metrics_sha256 == canonical_hash(
            report.render_verification.to_payload()
        )
        assert passport.prev_passport_sha256 == GENESIS_PASSPORT_SHA256
        assert len(passport.passport_id) == 32
        assert len(passport.merkle_root_sha256) == 64
        assert len(passport.hmac_sha256_signature) == 64

    def test_merkle_root_is_rfc6962_over_the_seven_receipts(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        conn = sqlite3.connect(orchestrator._db_path)
        try:
            receipts = [
                json.loads(receipt)
                for (receipt,) in conn.execute(
                    "SELECT receipt_json FROM workbench_steps_v2 ORDER BY rowid"
                )
            ]
        finally:
            conn.close()
        assert [receipt["stage"] for receipt in receipts] == list(PIPELINE_STAGES)
        leaves = [
            hashlib.sha256(
                b"\x00" + json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
            ).digest()
            for receipt in receipts
        ][:4]

        def node(left: bytes, right: bytes) -> bytes:
            return hashlib.sha256(b"\x01" + left + right).digest()

        assert node(node(leaves[0], leaves[1]), node(leaves[2], leaves[3])).hex()
        root = orchestrator.get_report("k", "p").passport.merkle_root_sha256
        assert (
            rfc6962_merkle_root(
                [
                    json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
                    for receipt in receipts
                ]
            )
            == root
        )

    def test_render_receipt_carries_the_measured_metrics(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        conn = sqlite3.connect(orchestrator._db_path)
        try:
            row = conn.execute(
                "SELECT receipt_json FROM workbench_steps_v2 WHERE stage = 'render_verify'"
            ).fetchone()
        finally:
            conn.close()
        receipt = json.loads(row[0])
        assert receipt["detail"] == report.rendered_artifact_sha256
        assert receipt["metrics"] == report.render_verification.to_payload()
        assert receipt["metrics"]["psnr_db"] > 40.0
        # The Merkle root therefore binds the *measured* metrics, not just a name:
        # re-rooting the same receipts with one metric altered must change it.
        conn = sqlite3.connect(orchestrator._db_path)
        try:
            receipts = [
                json.loads(stored)
                for (stored,) in conn.execute(
                    "SELECT receipt_json FROM workbench_steps_v2 ORDER BY rowid"
                )
            ]
        finally:
            conn.close()
        leaves = [
            json.dumps(item, sort_keys=True, separators=(",", ":")).encode() for item in receipts
        ]
        assert rfc6962_merkle_root(leaves) == report.passport.merkle_root_sha256
        receipts[4]["metrics"]["psnr_db"] = 0.0
        tampered = [
            json.dumps(item, sort_keys=True, separators=(",", ":")).encode() for item in receipts
        ]
        assert rfc6962_merkle_root(tampered) != report.passport.merkle_root_sha256

    def test_rfc6962_known_answers(self) -> None:
        leaf = lambda payload: hashlib.sha256(b"\x00" + payload).digest()  # noqa: E731
        node = lambda left, right: hashlib.sha256(b"\x01" + left + right).digest()  # noqa: E731
        assert rfc6962_merkle_root([b"x"]) == leaf(b"x").hex()
        two = node(leaf(b"x"), leaf(b"y"))
        assert rfc6962_merkle_root([b"x", b"y"]) == two.hex()
        three = node(two, leaf(b"z"))
        assert rfc6962_merkle_root([b"x", b"y", b"z"]) == three.hex()
        # A power-of-two tree splits in half; three leaves split 2 + 1.
        four = node(two, node(leaf(b"z"), leaf(b"w")))
        assert rfc6962_merkle_root([b"x", b"y", b"z", b"w"]) == four.hex()
        with pytest.raises(ValueError, match="at least one leaf"):
            rfc6962_merkle_root([])

    def test_signature_is_hmac_sha256_and_verifies(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        passport = report.passport
        expected = hmac.new(
            hashlib.sha256(b"nexus-workbench-passport-v1:" + KEY.encode()).digest(),
            json.dumps(passport.unsigned_payload(), sort_keys=True, separators=(",", ":")).encode(),
            hashlib.sha256,
        ).hexdigest()
        assert passport.hmac_sha256_signature == expected
        assert orchestrator.verify_passport(passport) is True
        assert orchestrator.verify_sealed_passport("p", "k") is True

    def test_tampered_passport_fails_verification(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        tampered = ArtifactPassport.from_payload(
            {**report.passport.to_payload(), "rendered_artifact_sha256": "0" * 64}
        )
        assert orchestrator.verify_passport(tampered) is False
        with pytest.raises(TypeError, match="must be an ArtifactPassport"):
            orchestrator.verify_passport("not-a-passport")  # type: ignore[arg-type]

    def test_a_different_key_cannot_verify(self, tmp_path: Path) -> None:
        first = WorkbenchOrchestrator(tmp_path / "a.db", cas_dir=tmp_path / "a", signing_key=KEY)
        other = WorkbenchOrchestrator(
            tmp_path / "b.db", cas_dir=tmp_path / "b", signing_key=OTHER_KEY
        )
        try:
            report = first.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
            assert other.verify_passport(report.passport) is False
        finally:
            first.close()
            other.close()

    def test_missing_or_tampered_ledger_rows_fail_closed(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        assert orchestrator.verify_sealed_passport("p", "missing") is False
        orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        conn = sqlite3.connect(orchestrator._db_path)
        try:
            conn.execute(
                "UPDATE workbench_steps_v2 SET receipt_json = ? WHERE stage = 'compile'",
                (json.dumps({"detail": "tampered", "stage": "compile"}),),
            )
            conn.commit()
        finally:
            conn.close()
        assert orchestrator.verify_sealed_passport("p", "k") is False

    def test_chain_links_are_unique_and_ordered(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        first = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k1")
        second = orchestrator.execute_vertical_slice("p", {}, (_clip("c2"),), "k2")
        third = orchestrator.execute_vertical_slice("p", {}, (_clip("c3"),), "k3")
        assert first.passport.prev_passport_sha256 == GENESIS_PASSPORT_SHA256
        assert second.passport.prev_passport_sha256 == first.passport.sha256()
        assert third.passport.prev_passport_sha256 == second.passport.sha256()
        assert (
            len(
                {
                    first.passport.passport_id,
                    second.passport.passport_id,
                    third.passport.passport_id,
                }
            )
            == 3
        )
        # A separate project starts its own chain.
        other = orchestrator.execute_vertical_slice("q", {}, (_clip("c1"),), "k1")
        assert other.passport.prev_passport_sha256 == GENESIS_PASSPORT_SHA256


class TestActorGate:
    def test_read_only_role_cannot_seal(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(SealRejectedError, match="may not seal"):
            orchestrator.execute_vertical_slice(
                "p", {}, (_clip("c1"),), "k", actor=Actor("viewer-1", role="viewer")
            )
        assert orchestrator.get_report("k", "p") is None

    def test_inactive_actor_cannot_seal(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(SealRejectedError):
            orchestrator.execute_vertical_slice(
                "p", {}, (_clip("c1"),), "k", actor=Actor("bob", status="SUSPENDED")
            )
        assert orchestrator.get_report("k", "p") is None

    def test_admin_role_may_seal(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice(
            "p", {}, (_clip("c1"),), "k", actor=Actor("root", role="studio_admin")
        )
        assert report.decision == "accept"
        assert orchestrator.verify_sealed_passport("p", "k") is True

    def test_actor_validation(self) -> None:
        with pytest.raises(ValueError, match="actor_id must be a non-empty string"):
            Actor("")
        with pytest.raises(ValueError, match="role must be a non-empty string"):
            Actor("a", role="")
        assert Actor("a").may_seal is True
        assert Actor("a", role="viewer").may_seal is False


class TestSigningKeyResolution:
    def _resolve(self, tmp_path: Path, key: Any) -> bytes:
        made = WorkbenchOrchestrator(tmp_path / "l.db", cas_dir=tmp_path / "cas", signing_key=key)
        try:
            return made._signing_key
        finally:
            made.close()

    def test_explicit_str_key_is_domain_separated(self, tmp_path: Path) -> None:
        assert (
            self._resolve(tmp_path, KEY)
            == hashlib.sha256(b"nexus-workbench-passport-v1:" + KEY.encode()).digest()
        )

    def test_bytes_key_is_used_verbatim(self, tmp_path: Path) -> None:
        assert self._resolve(tmp_path, OTHER_KEY) == OTHER_KEY
        assert self._resolve(tmp_path, bytearray(OTHER_KEY)) == OTHER_KEY

    def test_a_sixty_four_character_hex_key_is_decoded(self, tmp_path: Path) -> None:
        raw = bytes(range(32))
        assert self._resolve(tmp_path, raw.hex()) == raw

    def test_a_sixty_four_character_non_hex_key_is_hashed(self, tmp_path: Path) -> None:
        # 64 characters, so it *looks* like a hex key, but "z"/"q" are not hex
        # digits: it must fall back to being a passphrase, not be truncated.
        text = ("zqxjkvbwmfpgldhtcrsny0123456789abc" * 2)[:64]
        assert len(text) == 64
        assert (
            self._resolve(tmp_path, text)
            == hashlib.sha256(b"nexus-workbench-passport-v1:" + text.encode()).digest()
        )

    def test_invalid_keys_fail_closed(self, tmp_path: Path) -> None:
        with pytest.raises(mod.WorkbenchConfigurationError, match="must not be empty"):
            self._resolve(tmp_path, "")
        with pytest.raises(mod.WorkbenchConfigurationError, match="at least 32 high-entropy"):
            self._resolve(tmp_path, b"short")
        with pytest.raises(mod.WorkbenchConfigurationError, match="distinct byte values"):
            self._resolve(tmp_path, b"k" * 32)
        with pytest.raises(mod.WorkbenchConfigurationError, match="distinct byte values"):
            self._resolve(tmp_path, "k" * 32)
        with pytest.raises(TypeError, match="str, bytes, or None"):
            self._resolve(tmp_path, 42)

    def test_environment_key_is_used(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(mod._KEY_ENV, KEY)
        made = WorkbenchOrchestrator(tmp_path / "l.db", cas_dir=tmp_path / "cas")
        try:
            report = made.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
            assert made.verify_passport(report.passport) is True
            assert (
                made._signing_key
                == hashlib.sha256(b"nexus-workbench-passport-v1:" + KEY.encode()).digest()
            )
        finally:
            made.close()

    def test_legacy_environment_variable_is_still_honoured(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(mod._KEY_ENV, raising=False)
        monkeypatch.setenv(mod._LEGACY_KEY_ENV, KEY)
        made = WorkbenchOrchestrator(tmp_path / "l.db", cas_dir=tmp_path / "cas")
        try:
            assert (
                made._signing_key
                == hashlib.sha256(b"nexus-workbench-passport-v1:" + KEY.encode()).digest()
            )
        finally:
            made.close()

    def test_absent_key_persists_per_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(mod._KEY_ENV, raising=False)
        monkeypatch.delenv(mod._LEGACY_KEY_ENV, raising=False)
        first = WorkbenchOrchestrator(tmp_path / "a.db", cas_dir=tmp_path / "a")
        same_ledger = WorkbenchOrchestrator(tmp_path / "a.db", cas_dir=tmp_path / "a")
        other_ledger = WorkbenchOrchestrator(tmp_path / "b.db", cas_dir=tmp_path / "b")
        try:
            assert len(first._signing_key) == 32
            # Restarting against the same ledger reuses the sealed key; a
            # different ledger gets its own.
            assert same_ledger._signing_key == first._signing_key
            assert other_ledger._signing_key != first._signing_key
            key_file = tmp_path / "a.signing.key"
            assert key_file.is_file()
            assert (key_file.stat().st_mode & 0o777) == 0o600
            assert key_file.read_bytes() == first._signing_key
        finally:
            first.close()
            same_ledger.close()
            other_ledger.close()

    def test_production_requires_a_configured_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(mod._KEY_ENV, raising=False)
        monkeypatch.delenv(mod._LEGACY_KEY_ENV, raising=False)
        monkeypatch.setenv(mod._ENV_NAME, "production")
        with pytest.raises(mod.WorkbenchConfigurationError, match="required in production"):
            WorkbenchOrchestrator(tmp_path / "p.db")
        monkeypatch.delenv(mod._ENV_NAME)
        with pytest.raises(mod.WorkbenchConfigurationError, match="required in production"):
            WorkbenchOrchestrator(tmp_path / "p.db", require_configured_key=True)
        allowed = WorkbenchOrchestrator(tmp_path / "p.db", signing_key=KEY)
        try:
            assert allowed._signing_key
        finally:
            allowed.close()

    def test_a_corrupt_key_file_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(mod._KEY_ENV, raising=False)
        monkeypatch.delenv(mod._LEGACY_KEY_ENV, raising=False)
        (tmp_path / "c.signing.key").write_bytes(b"too-short")
        with pytest.raises(mod.WorkbenchConfigurationError, match="expected 32"):
            WorkbenchOrchestrator(tmp_path / "c.db")

    def test_in_memory_ledger_uses_a_per_process_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(mod._KEY_ENV, raising=False)
        monkeypatch.delenv(mod._LEGACY_KEY_ENV, raising=False)
        first = WorkbenchOrchestrator(":memory:")
        second = WorkbenchOrchestrator(":memory:")
        try:
            assert len(first._signing_key) == 32
            assert first._signing_key != second._signing_key
        finally:
            first.close()
            second.close()


class TestStrictFloats:
    def test_sentinels_and_nan(self) -> None:
        assert _strict_float(float("inf"), sentinel=99.0, name="x") == 99.0
        assert _strict_float(float("-inf"), sentinel=-120.0, name="x") == -120.0
        assert _strict_float(1.5, sentinel=0.0, name="x") == 1.5
        with pytest.raises(ValueError, match="is not a number"):
            _strict_float(float("nan"), sentinel=0.0, name="x")


class TestLedgerSchema:
    def test_wal_and_foreign_keys_are_enabled(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        conn = orchestrator._connect()
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {"workbench_runs_v2", "workbench_steps_v2", "workbench_passports"} <= tables

    def test_report_round_trips_through_the_ledger(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        stored = orchestrator.get_report("k", "p")
        assert stored == report
        assert stored is not None
        assert stored.passport.sha256() == report.passport.sha256()
        assert stored.render_verification == report.render_verification

    def test_in_memory_ledger(self) -> None:
        made = WorkbenchOrchestrator(":memory:", signing_key=KEY)
        try:
            report = made.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
            assert report.decision == "accept"
            assert made.get_report("k") == report
        finally:
            made.close()


class TestProvenanceSpelling:
    def test_canonical_hash_matches_provenance_legacy_scheme(self) -> None:
        from nexus_ai_agent.provenance.canonicalization import (
            CanonicalizationScheme,
            canonical_bytes,
        )

        payload = {"a": 1, "b": ["x", 2.5], "c": {"d": None}}
        assert (
            canonical_hash(payload)
            == hashlib.sha256(
                canonical_bytes(payload, CanonicalizationScheme.LEGACY_JSON_V1)
            ).hexdigest()
        )


class TestTimelineStillCompiles:
    def test_manifest_uses_the_canonical_track_order(self) -> None:
        clips = (
            _clip("b", Fraction(2)),
            _clip("a", Fraction(0)),
        )
        manifest = _build_manifest("p", {}, RationalTimeline(clips).clips)
        assert [fingerprint["clip_id"] for fingerprint in manifest.clip_fingerprints] == ["a", "b"]


# --------------------------------------------------------------------------- #
# P0/P1 AUDIT REMEDIATION — the 12 falsifiable findings
# --------------------------------------------------------------------------- #
def _lawed(clip: TimelineClip, law: CrossfadeLaw) -> TimelineClip:
    return dataclasses.replace(clip, crossfade_law=law)


def _effected(clip: TimelineClip, effects: tuple[Any, ...]) -> TimelineClip:
    return dataclasses.replace(clip, effects=effects)


class TestAuditRemediationIdempotency:
    def test_crossfade_law_change_conflicts(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        """Finding 1: the law changes every transition sample, so it is bound."""
        orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "key-law")
        equal_power = _lawed(_clip("c1"), CrossfadeLaw.EQUAL_POWER_CONSTANT_LOUDNESS)
        with pytest.raises(IdempotencyConflictError):
            orchestrator.execute_vertical_slice("p", {}, (equal_power,), "key-law")

    def test_crossfade_law_changes_the_rendered_artifact(self, tmp_path: Path) -> None:
        linear = WorkbenchOrchestrator(tmp_path / "l.db", cas_dir=tmp_path / "l", signing_key=KEY)
        power = WorkbenchOrchestrator(tmp_path / "p.db", cas_dir=tmp_path / "p", signing_key=KEY)
        try:
            with_fades = _clip("c1", Fraction(0), Fraction(2), fade_in=Fraction(1))
            first = linear.execute_vertical_slice("p", {}, (with_fades,), "k")
            second = power.execute_vertical_slice(
                "p", {}, (_lawed(with_fades, CrossfadeLaw.EQUAL_POWER_CONSTANT_LOUDNESS),), "k"
            )
        finally:
            linear.close()
            power.close()
        assert first.rendered_artifact_sha256 != second.rendered_artifact_sha256

    def test_effect_order_conflicts_and_changes_the_artifact(self, tmp_path: Path) -> None:
        """Finding 2: effect order is semantics, in the digest *and* the bytes."""
        forward = WorkbenchOrchestrator(tmp_path / "f.db", cas_dir=tmp_path / "f", signing_key=KEY)
        backward = WorkbenchOrchestrator(tmp_path / "b.db", cas_dir=tmp_path / "b", signing_key=KEY)
        first = _effected(_clip("c1"), ({"kind": "gain", "db": -6.0}, {"kind": "invert"}))
        swapped = _effected(_clip("c1"), ({"kind": "invert"}, {"kind": "gain", "db": -6.0}))
        try:
            report_a = forward.execute_vertical_slice("p", {}, (first,), "k")
            report_b = backward.execute_vertical_slice("p", {}, (swapped,), "k")
            assert report_a.rendered_artifact_sha256 != report_b.rendered_artifact_sha256
            assert report_a.payload_hash != report_b.payload_hash
            with pytest.raises(IdempotencyConflictError):
                forward.execute_vertical_slice("p", {}, (swapped,), "k")
        finally:
            forward.close()
            backward.close()


class TestFullPassportVerification:
    def test_a_fresh_orchestrator_on_the_same_ledger_verifies(self, tmp_path: Path) -> None:
        """Finding 3: restarting must not invalidate a sealed passport."""
        first = WorkbenchOrchestrator(tmp_path / "ledger.db", cas_dir=tmp_path / "cas")
        try:
            first.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        finally:
            first.close()
        restarted = WorkbenchOrchestrator(tmp_path / "ledger.db", cas_dir=tmp_path / "cas")
        try:
            report = restarted.verify_full_artifact_passport("p", "k")
            assert report.valid is True
            assert report.reason == "OK"
            assert all(ok for _, ok in report.checks)
            assert [name for name, _ in report.checks] == [
                "passport_recorded",
                "signature",
                "stage_receipts",
                "merkle_root",
                "previous_passport",
                "cas_artifact",
                "revision_binding",
            ]
            assert restarted.verify_sealed_passport("p", "k") is True
        finally:
            restarted.close()

    def test_unknown_passport_is_reported_not_guessed(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.verify_full_artifact_passport("p", "missing")
        assert report.valid is False
        assert report.reason == "PASSPORT_MISSING"
        with pytest.raises(ValueError, match="project_id"):
            orchestrator.verify_full_artifact_passport("", "k")
        with pytest.raises(ValueError, match="idempotency_key"):
            orchestrator.verify_full_artifact_passport("p", "")

    def test_cas_corruption_and_deletion_are_detected(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        """Finding 4: a passport is not valid if the bytes it names are gone."""
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        artifact = orchestrator.cas_path_for(report.rendered_artifact_sha256)
        payload = bytearray(artifact.read_bytes())
        payload[10] ^= 0xFF
        artifact.write_bytes(bytes(payload))
        corrupted = orchestrator.verify_full_artifact_passport("p", "k")
        assert corrupted.valid is False
        assert corrupted.reason == "CAS_ARTIFACT_CORRUPTED"

        artifact.unlink()
        missing = orchestrator.verify_full_artifact_passport("p", "k")
        assert missing.valid is False
        assert missing.reason == "CAS_ARTIFACT_MISSING"

    def test_cas_size_mismatch_is_detected(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        artifact = orchestrator.cas_path_for(report.rendered_artifact_sha256)
        artifact.write_bytes(artifact.read_bytes()[:-1])
        assert orchestrator.verify_full_artifact_passport("p", "k").reason == (
            "CAS_ARTIFACT_SIZE_MISMATCH"
        )

    def test_a_symlinked_cas_entry_is_refused(self, orchestrator, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        artifact = orchestrator.cas_path_for(report.rendered_artifact_sha256)
        target = tmp_path / "elsewhere.bin"
        target.write_bytes(artifact.read_bytes())
        artifact.unlink()
        artifact.symlink_to(target)
        assert orchestrator.verify_full_artifact_passport("p", "k").reason == (
            "CAS_ARTIFACT_CORRUPTED"
        )

    def test_tampered_passport_and_receipts_are_detected(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        conn = orchestrator._connect()
        stored = json.loads(
            conn.execute(
                "SELECT passport_json FROM workbench_passports WHERE idempotency_key = 'k'"
            ).fetchone()[0]
        )
        tampered = dict(stored)
        tampered["revision_pin"] = "f" * 64
        conn.execute(
            "UPDATE workbench_passports SET passport_json = ? WHERE idempotency_key = 'k'",
            (json.dumps(tampered),),
        )
        conn.commit()
        assert orchestrator.verify_full_artifact_passport("p", "k").reason == (
            "PASSPORT_DIGEST_MISMATCH"
        )

        conn.execute(
            "UPDATE workbench_passports SET passport_json = ? WHERE idempotency_key = 'k'",
            (json.dumps(stored),),
        )
        conn.execute(
            "DELETE FROM workbench_steps_v2 WHERE idempotency_key = 'k' AND stage = 'decision'"
        )
        conn.commit()
        assert orchestrator.verify_full_artifact_passport("p", "k").reason == (
            "STAGE_RECEIPTS_INCOMPLETE"
        )
        assert report.passport is not None

    def test_a_wrong_signing_key_is_detected(self, orchestrator, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
        orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        stranger = WorkbenchOrchestrator(
            tmp_path / "ledger.db", cas_dir=tmp_path / "cas", signing_key=OTHER_KEY
        )
        try:
            assert stranger.verify_full_artifact_passport("p", "k").reason == "SIGNATURE_INVALID"
        finally:
            stranger.close()

    def test_a_broken_predecessor_chain_is_detected(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k1")
        orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k2")
        conn = orchestrator._connect()
        conn.execute(
            "UPDATE workbench_passports SET passport_json = '{}' WHERE idempotency_key = 'k1'"
        )
        conn.commit()
        assert orchestrator.verify_full_artifact_passport("p", "k2").reason == (
            "PREVIOUS_PASSPORT_INVALID"
        )

    def test_a_genesis_passport_with_no_predecessor_is_valid(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        assert report.passport.prev_passport_sha256 == GENESIS_PASSPORT_SHA256
        assert orchestrator.verify_full_artifact_passport("p", "k").valid is True


class TestRealMediaPipeline:
    def _wav(self, path: Path, *, samples: int = 4800, rate: int = 48000) -> None:
        import math
        import wave as wave_module

        frames = bytearray()
        for index in range(samples):
            value = int(20000 * math.sin(2.0 * math.pi * 440.0 * index / rate))
            frames += value.to_bytes(2, "little", signed=True) * 2
        with wave_module.open(str(path), "wb") as handle:
            handle.setnchannels(2)
            handle.setsampwidth(2)
            handle.setframerate(rate)
            handle.writeframes(bytes(frames))

    def test_real_media_file_is_decoded_and_reported_honestly(self, tmp_path: Path) -> None:
        """Finding 10: a real file is decoded, and the report says so."""
        source = tmp_path / "source.wav"
        self._wav(source)
        orchestrator = WorkbenchOrchestrator(
            tmp_path / "l.db", cas_dir=tmp_path / "cas", signing_key=KEY
        )
        try:
            clip = dataclasses.replace(
                _clip("c1"),
                source_path=str(source),
                sha256_digest=hashlib.sha256(source.read_bytes()).hexdigest(),
            )
            report = orchestrator.execute_vertical_slice("p", {"resolution": [8, 8]}, (clip,), "k")
            metrics = report.render_verification
            assert metrics.render_source_mode == RENDER_SOURCE_MODE_REAL
            assert metrics.real_media_clip_count == 1
            assert metrics.synthetic_clip_count == 0
            # The standard export is decodable and complete: no truncation.
            import wave as wave_module

            wav_path = orchestrator.wav_path_for(metrics.rendered_wav_sha256)
            with wave_module.open(str(wav_path), "rb") as handle:
                assert handle.getframerate() == 48000
                assert handle.getnframes() == metrics.audio_sample_count
                assert handle.getnchannels() == 2
                assert len(handle.readframes(handle.getnframes())) > 0
        finally:
            orchestrator.close()

    def test_synthetic_render_is_labelled_synthetic(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
        assert report.render_verification.render_source_mode == RENDER_SOURCE_MODE_SYNTHETIC
        assert report.render_verification.synthetic_clip_count == 1

    def test_undecodable_media_fails_closed(self, tmp_path: Path) -> None:
        broken = tmp_path / "broken.wav"
        broken.write_bytes(b"not a wave file")
        orchestrator = WorkbenchOrchestrator(
            tmp_path / "l.db", cas_dir=tmp_path / "cas", signing_key=KEY
        )
        try:
            clip = dataclasses.replace(_clip("c1"), source_path=str(broken))
            with pytest.raises(MediaDecodeError):
                orchestrator.execute_vertical_slice("p", {}, (clip,), "k")
            # The failed attempt leaves neither a reservation nor a CAS blob.
            assert orchestrator.get_report("k", "p") is None
            assert not any((tmp_path / "cas").glob("*.wbx"))
        finally:
            orchestrator.close()

    def test_a_symlinked_media_file_is_refused(self, tmp_path: Path) -> None:
        target = tmp_path / "real.wav"
        self._wav2(target)
        link = tmp_path / "link.wav"
        link.symlink_to(target)
        orchestrator = WorkbenchOrchestrator(
            tmp_path / "l.db", cas_dir=tmp_path / "cas", signing_key=KEY
        )
        try:
            clip = dataclasses.replace(_clip("c1"), source_path=str(link))
            with pytest.raises(MediaDecodeError, match="symlink"):
                orchestrator.execute_vertical_slice("p", {}, (clip,), "k")
        finally:
            orchestrator.close()

    def _wav2(self, path: Path) -> None:
        self._wav(path)


class TestResourceBounds:
    def test_oversized_canvas_is_refused_before_allocation(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(WorkbenchValidationError, match="pixel cap"):
            orchestrator.execute_vertical_slice(
                "p", {"resolution": [16384, 16384]}, (_clip("c1"),), "k"
            )
        # A dimension outside the canvas rails is refused too.
        with pytest.raises(WorkbenchValidationError, match="outside 1..3840"):
            orchestrator.execute_vertical_slice("p", {"resolution": [3841, 1]}, (_clip("c1"),), "k")
        with pytest.raises(WorkbenchValidationError, match="outside 1..3840"):
            orchestrator.execute_vertical_slice("p", {"resolution": [9000, 1]}, (_clip("c1"),), "k")

    def test_too_many_clips_are_refused(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        clips = tuple(_clip(f"c{i}", Fraction(0)) for i in range(500))
        with pytest.raises(WorkbenchValidationError, match=r"clip count 500 is outside"):
            orchestrator.execute_vertical_slice("p", {}, clips, "k")

    def test_a_truncating_frame_budget_is_refused(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(WorkbenchValidationError, match="would truncate"):
            orchestrator.execute_vertical_slice("p", {"frames": 6}, (_clip("c1"),), "k")

    def test_a_timeline_longer_than_the_cap_is_refused(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(WorkbenchValidationError, match="exceeds the 300s cap"):
            orchestrator.execute_vertical_slice(
                "p", {}, (_clip("c1", Fraction(0), Fraction(400)),), "k"
            )

    def test_a_canvas_beyond_the_pixel_cap_is_refused(self, orchestrator) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(WorkbenchValidationError, match="pixel cap"):
            orchestrator.execute_vertical_slice(
                "p", {"resolution": [3000, 3000]}, (_clip("c1"),), "k"
            )
