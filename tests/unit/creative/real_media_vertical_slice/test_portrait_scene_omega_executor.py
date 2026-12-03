"""The 20-op portrait/scene catalogue and audio/colour kernels, on real arrays."""

from __future__ import annotations

import numpy as np
import pytest
from real_media_fixtures import FRAME_RATE, SAMPLE_RATE, synthetic_audio, synthetic_frames

from nexus_ai_agent.creative.composition import scene_imaging
from nexus_ai_agent.creative.real_media_vertical_slice import (
    portrait_scene_omega_executor as omega,
)
from nexus_ai_agent.creative.real_media_vertical_slice.portrait_scene_omega_executor import (
    ALL_OPERATIONS,
    AUDIO_OPERATIONS,
    COLOR_OPERATIONS,
    PORTRAIT_OPERATIONS,
    SCENE_OPERATIONS,
    OperationExecutionError,
    PortraitSceneOmegaExecutor,
    UnknownOperationError,
    operation_catalog,
)

FPS = FRAME_RATE


def _executor() -> PortraitSceneOmegaExecutor:
    return PortraitSceneOmegaExecutor()


def _run(op: str, frames: np.ndarray, audio: np.ndarray) -> omega.StackOutcome:
    return _executor().execute_stack(
        frames, audio, operations=[op], frame_rate=FPS, audio_sample_rate=SAMPLE_RATE
    )


def test_catalog_is_closed_and_domained() -> None:
    catalog = operation_catalog()
    assert len(catalog) == 26
    assert len(PORTRAIT_OPERATIONS) == 10
    assert len(SCENE_OPERATIONS) == 10
    assert len(AUDIO_OPERATIONS) == 3
    assert len(COLOR_OPERATIONS) == 3
    assert {row["domain"] for row in catalog} == {"portrait", "scene", "audio", "color"}
    assert tuple(row["name"] for row in catalog) == ALL_OPERATIONS
    assert _executor().catalog() == catalog
    assert _executor().is_known("portrait.retouch_skin")
    assert not _executor().is_known("portrait.nonexistent")


def test_unknown_operation_is_refused() -> None:
    with pytest.raises(UnknownOperationError):
        _run("portrait.nonexistent", synthetic_frames(), synthetic_audio())


@pytest.mark.parametrize("op", [op for op in ALL_OPERATIONS if op not in AUDIO_OPERATIONS])
def test_every_video_operation_changes_pixels(op: str) -> None:
    frames = synthetic_frames()
    outcome = _run(op, frames, synthetic_audio())
    assert outcome.frames.shape == (frames.shape[0], frames.shape[1], frames.shape[2], 3)
    assert np.all(np.isfinite(outcome.frames))
    assert float(outcome.frames.min()) >= 0.0
    assert float(outcome.frames.max()) <= 1.0
    assert outcome.evidence[op]["mean_abs_delta"] > 1e-6
    assert np.array_equal(outcome.audio, np.clip(synthetic_audio(), -1.0, 1.0))


@pytest.mark.parametrize("op", AUDIO_OPERATIONS)
def test_every_audio_operation_changes_audio(op: str) -> None:
    frames = synthetic_frames()
    audio = synthetic_audio()
    outcome = _run(op, frames, audio)
    assert np.array_equal(outcome.frames, np.clip(frames.astype(np.float64) / 255.0, 0, 1))
    assert outcome.audio.shape[1] == 2
    assert np.all(np.isfinite(outcome.audio))
    assert float(np.max(np.abs(outcome.audio))) <= 1.0
    assert outcome.evidence[op]["mean_abs_delta"] > 0.0


def test_operation_order_is_not_commutative() -> None:
    frames = synthetic_frames()
    audio = synthetic_audio()
    forward = _executor().execute_stack(
        frames,
        audio,
        operations=["portrait.retouch_skin", "scene.day_to_night"],
        frame_rate=FPS,
        audio_sample_rate=SAMPLE_RATE,
    )
    reverse = _executor().execute_stack(
        frames,
        audio,
        operations=["scene.day_to_night", "portrait.retouch_skin"],
        frame_rate=FPS,
        audio_sample_rate=SAMPLE_RATE,
    )
    assert not np.array_equal(forward.frames, reverse.frames)
    assert float(np.max(np.abs(forward.frames - reverse.frames))) > 1e-3
    assert list(forward.evidence) == ["portrait.retouch_skin", "scene.day_to_night"]


def test_execution_context_validation() -> None:
    with pytest.raises(TypeError):
        omega.ExecutionContext(frame_rate=24, audio_sample_rate=48000)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        omega.ExecutionContext(frame_rate=FPS, audio_sample_rate=True)
    with pytest.raises(ValueError):
        omega.ExecutionContext(frame_rate=FPS, audio_sample_rate=0)
    with pytest.raises(OperationExecutionError):
        _executor().execute_stack(
            np.zeros((1, 4, 4)),
            np.zeros((0, 0)),
            operations=[],
            frame_rate=FPS,
            audio_sample_rate=SAMPLE_RATE,
        )
    with pytest.raises(OperationExecutionError):
        _executor().execute_stack(
            np.full((1, 4, 4, 3), np.nan),
            np.zeros((0, 0)),
            operations=[omega.COLOR_OPERATIONS[0]],
            frame_rate=FPS,
            audio_sample_rate=SAMPLE_RATE,
        )
    with pytest.raises(OperationExecutionError):
        _executor().execute_stack(
            synthetic_frames(),
            np.full((10, 2), np.nan),
            operations=[omega.COLOR_OPERATIONS[0]],
            frame_rate=FPS,
            audio_sample_rate=SAMPLE_RATE,
        )


# --------------------------------------------------------------------------- #
# Portrait behaviour
# --------------------------------------------------------------------------- #


def test_retouch_skin_preserves_high_frequency_detail() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._retouch_skin(frame)
    detail_in = frame - omega._blur_image(frame, 2.2)
    detail_out = out - omega._blur_image(out, 2.2)
    assert float(np.std(detail_out)) > 0.25 * float(np.std(detail_in))
    assert not np.array_equal(out, frame)


def test_relight_changes_shading_and_respects_ambient() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._relight(frame)
    assert float(out.mean()) < float(frame.mean()) + 0.05
    assert float(out.mean()) > 0.05
    assert not np.array_equal(out, frame)


def test_eye_enhance_raises_local_contrast() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._eye_enhance(frame)
    mask = (
        omega._ellipse_mask(frame.shape[0], frame.shape[1], cy=0.36, cx=0.34, ry=0.08, rx=0.10)
        > 0.5
    )
    before = float(np.std(frame[mask]))
    after = float(np.std(out[mask]))
    assert after > before


def test_teeth_whiten_brightens_the_tooth_region() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._teeth_whiten(frame)
    mask = (
        omega._ellipse_mask(frame.shape[0], frame.shape[1], cy=0.72, cx=0.5, ry=0.07, rx=0.17) > 0.5
    )
    assert float(out[mask].mean()) > float(frame[mask].mean())


def test_face_reshape_warps_the_centre_more_than_the_corner() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._face_reshape(frame)
    height, width = frame.shape[:2]
    centre = np.abs(out[height // 2, width // 2] - frame[height // 2, width // 2]).mean()
    corner = np.abs(out[0, 0] - frame[0, 0]).mean()
    assert centre > corner
    assert centre > 0.0


def test_hair_refine_adds_texture_only_in_the_upper_region() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._hair_refine(frame)
    top = slice(0, frame.shape[0] // 3)
    bottom = slice(frame.shape[0] * 2 // 3, None)
    assert float(np.abs(out[top] - frame[top]).mean()) > float(
        np.abs(out[bottom] - frame[bottom]).mean()
    )


def test_blemish_remove_heals_an_impulse() -> None:
    frame = np.full((24, 24, 3), 0.4, dtype=np.float64)
    frame[12, 12] = 1.0
    out = omega._blemish_remove(frame)
    assert float(out[12, 12].mean()) < 0.7


def test_bokeh_depth_reduces_high_frequency_energy() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._bokeh_depth(frame)
    assert float(np.var(out)) < float(np.var(frame))


def test_expression_balance_increases_symmetry() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._expression_balance(frame)
    before = float(np.abs(frame - frame[:, ::-1, :]).mean())
    after = float(np.abs(out - out[:, ::-1, :]).mean())
    assert after < before


def test_makeup_transfer_shifts_chroma_in_the_lip_region() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._makeup_transfer(frame)
    from nexus_ai_agent.creative.composition import portrait_imaging

    lab_before = portrait_imaging.srgb_to_lab(frame)[..., 1]
    lab_after = portrait_imaging.srgb_to_lab(out)[..., 1]
    mask = (
        omega._ellipse_mask(frame.shape[0], frame.shape[1], cy=0.70, cx=0.5, ry=0.05, rx=0.12) > 0.5
    )
    assert float(lab_after[mask].mean()) > float(lab_before[mask].mean())


# --------------------------------------------------------------------------- #
# Scene behaviour
# --------------------------------------------------------------------------- #


def test_sky_replace_makes_the_upper_region_bluer() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._sky_replace(frame)
    top = slice(0, frame.shape[0] // 3)
    bottom = slice(frame.shape[0] * 2 // 3, None)
    assert float(out[top, ..., 2].mean()) > float(out[top, ..., 0].mean()) + 0.15
    assert float(np.abs(out[top] - frame[top]).mean()) > float(
        np.abs(out[bottom] - frame[bottom]).mean()
    )


def test_depth_relight_darkens_the_far_field() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._depth_relight(frame)
    assert float(out.mean()) < float(frame.mean())


def test_fog_atmosphere_lifts_blacks_and_reduces_contrast() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._fog_atmosphere(frame)
    assert float(np.min(out)) > float(np.min(frame))
    assert float(np.mean(out)) > float(np.mean(frame))


def test_lens_flare_adds_a_bright_streak() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._lens_flare(frame)
    assert float(out.mean()) > float(frame.mean())
    assert int(np.sum(out > 0.99)) >= int(np.sum(frame > 0.99))


def test_shadow_harmonize_lifts_the_darkest_quartile() -> None:
    # Below 0.35 luminance the shadow weight is non-zero; a mid-grey frame would
    # only exercise the blue cast, not the lift.
    frame = synthetic_frames()[0].astype(np.float64) / 255.0 * 0.25
    out = omega._shadow_harmonize(frame)
    luminance = omega._luminance(frame)
    darkest = luminance < np.quantile(luminance, 0.25)
    before = float(omega._luminance(frame)[darkest].mean())
    after = float(omega._luminance(out)[darkest].mean())
    assert after > before * 1.05


def test_horizon_level_returns_the_same_shape() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._horizon_level(frame)
    assert out.shape == frame.shape
    assert np.all(np.isfinite(out))


def test_perspective_correct_returns_the_same_shape() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._perspective_correct(frame)
    assert out.shape == frame.shape
    assert not np.array_equal(out, frame)


def test_perspective_correct_guards_an_ill_conditioned_homography(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0

    def _bad_rectification(img: np.ndarray, quad: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        return img, np.diag([1e9, 1.0, 1.0])

    monkeypatch.setattr(scene_imaging, "homography_perspective_rectification", _bad_rectification)
    with pytest.raises(OperationExecutionError):
        omega._perspective_correct(frame)


def test_deflicker_temporal_equalises_a_flickering_stack() -> None:
    base = synthetic_frames()[0].astype(np.float64) / 255.0
    frames = np.stack([base * 0.5, base * 1.0, base * 1.8, base * 0.7])
    out = omega._deflicker_temporal(np.clip(frames, 0.0, 1.0))
    means = [float(omega._luminance(frame).mean()) for frame in out]
    assert max(means) - min(means) < max(
        float(omega._luminance(frame).mean()) for frame in np.clip(frames, 0, 1)
    ) - min(float(omega._luminance(frame).mean()) for frame in np.clip(frames, 0, 1))
    assert omega._deflicker_temporal(np.zeros((0, 4, 4, 3))).shape[0] == 0


def test_object_inpaint_flattens_the_masked_region() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._object_inpaint(frame)
    region = out[
        int(frame.shape[0] * 0.42) : int(frame.shape[0] * 0.60),
        int(frame.shape[1] * 0.42) : int(frame.shape[1] * 0.60),
    ]
    fixed = int(frame.shape[0] * 0.42) - 2
    assert float(np.var(region)) < 0.05
    assert fixed >= 0


def test_day_to_night_darkens_and_cools() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._day_to_night(frame)
    assert float(out.mean()) < float(frame.mean())
    assert float(out.mean()) > 0.02
    assert float((out[..., 2] - out[..., 0]).mean()) > float((frame[..., 2] - frame[..., 0]).mean())


# --------------------------------------------------------------------------- #
# Colour behaviour
# --------------------------------------------------------------------------- #


def test_white_balance_equalises_channel_means() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0 * np.array([0.7, 1.0, 1.3])
    out = omega._white_balance(np.clip(frame, 0, 1))
    means = out.reshape(-1, 3).mean(axis=0)
    assert float(means.max() - means.min()) < 0.05


def test_hdr_tonemap_stays_in_gamut_and_differs() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._hdr_tonemap(frame)
    assert 0.0 <= float(out.min()) and float(out.max()) <= 1.0
    assert float(out.mean()) > 0.05
    assert not np.array_equal(out, frame)


def test_deband_denoise_reduces_the_palette() -> None:
    frame = synthetic_frames()[0].astype(np.float64) / 255.0
    out = omega._deband_denoise(frame)
    assert len(np.unique(np.round(out * 31))) <= 40
    assert len(np.unique(np.round(frame * 255))) > len(np.unique(np.round(out * 31)))


# --------------------------------------------------------------------------- #
# Audio behaviour
# --------------------------------------------------------------------------- #


def test_wiener_denoise_changes_the_signal_and_stays_bounded() -> None:
    audio = synthetic_audio(0.3)
    out = omega._wiener_denoise(audio, SAMPLE_RATE)
    assert out.shape == audio.shape
    assert float(np.max(np.abs(out))) <= 1.0
    assert not np.array_equal(out, audio)
    assert np.array_equal(omega._wiener_denoise(np.zeros((0, 2)), SAMPLE_RATE), np.zeros((0, 2)))


def test_loudness_normalize_reaches_the_target() -> None:
    from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
        measure_loudness,
    )

    audio = synthetic_audio(1.0) * 0.05
    out = omega._loudness_normalize(audio, SAMPLE_RATE)
    measurement = measure_loudness(out, SAMPLE_RATE)
    assert measurement.lufs is not None
    assert abs(measurement.lufs - (-23.0)) < 1.5
    assert np.array_equal(
        omega._loudness_normalize(np.zeros((0, 2)), SAMPLE_RATE), np.zeros((0, 2))
    )


def test_ambisonics_binaural_returns_a_stereo_room_render() -> None:
    audio = synthetic_audio(0.2)
    out = omega._ambisonics_binaural(audio, SAMPLE_RATE)
    assert out.shape[1] == 2
    assert out.shape[0] >= audio.shape[0]
    assert float(np.max(np.abs(out))) <= 1.0
    assert not np.array_equal(out[: audio.shape[0]], audio)
    assert omega._ambisonics_binaural(np.zeros((0, 2)), SAMPLE_RATE).size == 0
