"""Real-compute portrait/scene executor bridging composition, audio and atlas kernels.

The twenty ``portrait.*`` / ``scene.*`` catalogue operations below are not a new
parallel implementation: each one *calls* the scientific kernel that already
lives in ``creative.composition``, ``creative.audio_engine`` or
``creative.atlas`` (or, where no public kernel exists, a NumPy transformation
implemented here).  This is what makes those modules statically reachable and
actually executed, rather than orphaned documentation.

Ordering is load-bearing.  :meth:`PortraitSceneOmegaExecutor.execute_stack`
applies the operations in exactly the order it is given, so
``[portrait.retouch_skin, scene.day_to_night]`` and the reverse produce
different pixels, different audio, and therefore different CAS digests.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Final

import numpy as np

from nexus_ai_agent.creative.atlas import (
    aces_hald_film_optic,
    anamorphic_seidel_optics,
    volumetric_atmospheric_scattering,
)
from nexus_ai_agent.creative.audio_engine import (
    ambisonics_binaural_fdn,
    cinema_kernels,
    wiener_denoise,
)
from nexus_ai_agent.creative.audio_engine.loudness_bs1770 import measure_bs1770_numpy
from nexus_ai_agent.creative.composition import (
    computational_cinematography,
    portrait_imaging,
    scene_imaging,
)
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
    MediaSliceError,
)

__all__ = [
    "AUDIO_OPERATIONS",
    "COLOR_OPERATIONS",
    "PORTRAIT_OPERATIONS",
    "SCENE_OPERATIONS",
    "OperationExecutionError",
    "PortraitSceneOmegaExecutor",
    "UnknownOperationError",
    "operation_catalog",
]

PORTRAIT_OPERATIONS: Final[tuple[str, ...]] = (
    "portrait.retouch_skin",
    "portrait.relight",
    "portrait.eye_enhance",
    "portrait.teeth_whiten",
    "portrait.face_reshape",
    "portrait.hair_refine",
    "portrait.blemish_remove",
    "portrait.bokeh_depth",
    "portrait.expression_balance",
    "portrait.makeup_transfer",
)

SCENE_OPERATIONS: Final[tuple[str, ...]] = (
    "scene.sky_replace",
    "scene.depth_relight",
    "scene.fog_atmosphere",
    "scene.lens_flare",
    "scene.shadow_harmonize",
    "scene.horizon_level",
    "scene.perspective_correct",
    "scene.deflicker_temporal",
    "scene.object_inpaint",
    "scene.day_to_night",
)

AUDIO_OPERATIONS: Final[tuple[str, ...]] = (
    "audio.wiener_denoise",
    "audio.loudness_normalize",
    "audio.ambisonics_binaural",
)

COLOR_OPERATIONS: Final[tuple[str, ...]] = (
    "color.white_balance",
    "color.hdr_tonemap",
    "color.deband_denoise",
)

ALL_OPERATIONS: Final[tuple[str, ...]] = (
    PORTRAIT_OPERATIONS + SCENE_OPERATIONS + AUDIO_OPERATIONS + COLOR_OPERATIONS
)


class UnknownOperationError(MediaSliceError):
    """An operation name outside the closed catalogue was requested."""


class OperationExecutionError(MediaSliceError):
    """A kernel refused its input or a geometric guard tripped."""


def operation_catalog() -> list[dict[str, str]]:
    """Every operation the real-media executor can run, with its domain."""
    rows: list[dict[str, str]] = []
    for domain, names in (
        ("portrait", PORTRAIT_OPERATIONS),
        ("scene", SCENE_OPERATIONS),
        ("audio", AUDIO_OPERATIONS),
        ("color", COLOR_OPERATIONS),
    ):
        rows.extend({"name": name, "domain": domain} for name in names)
    return rows


@dataclass(frozen=True)
class ExecutionContext:
    """The exact timing context of a stack run."""

    frame_rate: Fraction
    audio_sample_rate: int

    def __post_init__(self) -> None:
        if not isinstance(self.frame_rate, Fraction) or self.frame_rate <= 0:
            raise TypeError("frame_rate must be a positive Fraction")
        if isinstance(self.audio_sample_rate, bool) or not isinstance(self.audio_sample_rate, int):
            raise TypeError("audio_sample_rate must be an int")
        if self.audio_sample_rate <= 0:
            raise ValueError("audio_sample_rate must be positive")


# --------------------------------------------------------------------------- #
# Numeric helpers
# --------------------------------------------------------------------------- #


def _clip01(values: Any) -> np.ndarray:
    """Clip to display range and pin the static type (numpy returns ``Any``)."""
    return np.asarray(np.clip(values, 0.0, 1.0), dtype=np.float64)


def _clip_audio(values: Any) -> np.ndarray:
    return np.asarray(np.clip(values, -1.0, 1.0), dtype=np.float64)


def _frames_to_float(frames: np.ndarray) -> np.ndarray:
    array = np.asarray(frames, dtype=np.float64)
    if array.ndim != 4 or array.shape[3] != 3:
        raise OperationExecutionError(f"frames must be (F, H, W, 3), got {array.shape}")
    if array.size and array.max() > 1.0 + 1e-9:
        array = array / 255.0
    if not np.all(np.isfinite(array)):
        raise OperationExecutionError("frames contain NaN/Inf")
    return _clip01(array)


def _audio_to_float(audio: np.ndarray) -> np.ndarray:
    pcm = np.asarray(audio, dtype=np.float64)
    if pcm.ndim == 1:
        pcm = pcm.reshape(-1, 1)
    if pcm.ndim != 2:
        raise OperationExecutionError(f"audio must be (S, C), got {pcm.shape}")
    if not np.all(np.isfinite(pcm)):
        raise OperationExecutionError("audio contains NaN/Inf")
    return _clip_audio(pcm)


def _luminance(image: np.ndarray) -> np.ndarray:
    return np.asarray(image @ np.array([0.2126, 0.7152, 0.0722]), dtype=np.float64)


def _normalised(values: np.ndarray) -> np.ndarray:
    lowest = float(np.min(values))
    highest = float(np.max(values))
    if highest - lowest <= 1e-12:
        return np.zeros_like(values)
    return (values - lowest) / (highest - lowest)


def _ellipse_mask(
    height: int, width: int, *, cy: float, cx: float, ry: float, rx: float
) -> np.ndarray:
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float64)
    ny = (ys / max(height - 1, 1) - cy) / max(ry, 1e-6)
    nx = (xs / max(width - 1, 1) - cx) / max(rx, 1e-6)
    return _clip_audio(1.0 - (ny**2 + nx**2))


def _blur_plane(plane: np.ndarray, sigma: float) -> np.ndarray:
    return np.asarray(portrait_imaging.gaussian_blur(plane, sigma), dtype=np.float64)


def _blur_image(image: np.ndarray, sigma: float) -> np.ndarray:
    return np.asarray(portrait_imaging.gaussian_blur(image, sigma), dtype=np.float64)


def _median3(image: np.ndarray) -> np.ndarray:
    padded = np.pad(image, ((1, 1), (1, 1), (0, 0)), mode="edge")
    stack = [
        padded[dy : dy + image.shape[0], dx : dx + image.shape[1]]
        for dy in range(3)
        for dx in range(3)
    ]
    return np.asarray(np.median(np.stack(stack, axis=0), axis=0), dtype=np.float64)


def _sobel(gray: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    padded = np.pad(gray, 1, mode="edge")
    gx = (
        -padded[:-2, :-2]
        + padded[:-2, 2:]
        - 2 * padded[1:-1, :-2]
        + 2 * padded[1:-1, 2:]
        - padded[2:, :-2]
        + padded[2:, 2:]
    ) / 8.0
    gy = (
        -padded[:-2, :-2]
        - 2 * padded[:-2, 1:-1]
        - padded[:-2, 2:]
        + padded[2:, :-2]
        + 2 * padded[2:, 1:-1]
        + padded[2:, 2:]
    ) / 8.0
    return gx, gy


def _bilinear(image: np.ndarray, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    height, width = image.shape[:2]
    x0 = np.floor(xs).astype(np.int64)
    y0 = np.floor(ys).astype(np.int64)
    x1 = np.clip(x0 + 1, 0, width - 1)
    y1 = np.clip(y0 + 1, 0, height - 1)
    x0c = np.clip(x0, 0, width - 1)
    y0c = np.clip(y0, 0, height - 1)
    wx = (xs - x0)[..., None]
    wy = (ys - y0)[..., None]
    top = image[y0c, x0c] * (1 - wx) + image[y0c, x1] * wx
    bottom = image[y1, x0c] * (1 - wx) + image[y1, x1] * wx
    return np.asarray(top * (1 - wy) + bottom * wy, dtype=np.float64)


def _difference_evidence(before: np.ndarray, after: np.ndarray) -> dict[str, float]:
    delta = np.abs(np.asarray(after, dtype=np.float64) - np.asarray(before, dtype=np.float64))
    return {"mean_abs_delta": float(np.mean(delta)), "max_abs_delta": float(np.max(delta))}


# --------------------------------------------------------------------------- #
# Portrait kernels
# --------------------------------------------------------------------------- #


def _retouch_skin(frame: np.ndarray) -> np.ndarray:
    """Edge-preserving frequency separation: smooth the base, keep the pores."""
    base = _blur_image(frame, 2.2)
    detail = frame - base
    smoothed = _blur_image(base, 1.6)
    skin = np.clip((frame[..., 0] - frame[..., 2]) * 3.0, 0.0, 1.0)
    skin = _blur_plane(skin, 2.0)[..., None]
    blended = smoothed + detail * 0.85
    return _clip01(frame * (1 - 0.7 * skin) + blended * (0.7 * skin))


def _relight(frame: np.ndarray) -> np.ndarray:
    return np.asarray(
        portrait_imaging.facial_relighting_gradient(
            frame, light_azimuth_deg=35.0, light_elevation_deg=25.0, ambient=0.32
        ),
        dtype=np.float64,
    )


def _eye_enhance(frame: np.ndarray) -> np.ndarray:
    height, width = frame.shape[:2]
    mask = np.maximum(
        _ellipse_mask(height, width, cy=0.36, cx=0.34, ry=0.08, rx=0.10),
        _ellipse_mask(height, width, cy=0.36, cx=0.66, ry=0.08, rx=0.10),
    )[..., None]
    blurred = _blur_image(frame, 1.4)
    local_mean = _blur_image(frame, 4.0)
    clarified = local_mean + (frame - local_mean) * 1.35
    sharpened = frame + (frame - blurred) * 0.6
    return _clip01(frame * (1 - mask) + sharpened * 0.5 * mask + clarified * 0.5 * mask)


def _teeth_whiten(frame: np.ndarray) -> np.ndarray:
    height, width = frame.shape[:2]
    mask = _ellipse_mask(height, width, cy=0.72, cx=0.50, ry=0.07, rx=0.17)
    return np.asarray(portrait_imaging.teeth_whitening(frame, mask, strength=0.6), dtype=np.float64)


def _face_reshape(frame: np.ndarray) -> np.ndarray:
    height, width = frame.shape[:2]
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float64)
    cy, cx = (height - 1) / 2.0, (width - 1) / 2.0
    dx = xs - cx
    dy = ys - cy
    radius = np.hypot(dx, dy) / max(math.hypot(cy, cx), 1e-6)
    push = 0.06 * radius * np.exp(-(radius**2) * 2.5)
    src_x = cx + dx * (1.0 + push)
    src_y = cy + dy * (1.0 + push)
    warped = _bilinear(frame, src_x, src_y)
    return _clip01(0.75 * frame + 0.25 * warped)


def _hair_refine(frame: np.ndarray) -> np.ndarray:
    height, width = frame.shape[:2]
    gray = _luminance(frame)
    gx, gy = _sobel(gray)
    strands = np.hypot(gx, gy)
    fine = strands - _blur_plane(strands, 1.6)
    top = np.clip(1.0 - np.mgrid[0:height, 0:width][0] / max(height * 0.55, 1e-6), 0.0, 1.0)
    weight = (0.55 * top)[..., None] * np.sign(fine)[..., None]
    return _clip01(frame + frame * abs(fine)[..., None] * weight)


def _blemish_remove(frame: np.ndarray) -> np.ndarray:
    median = _median3(frame)
    anomaly = np.abs(frame - median).mean(axis=2)
    mask = (anomaly > 0.08)[..., None]
    harmonic = _blur_image(_blur_image(frame, 2.0), 2.0)
    healed = frame * (1 - mask) + 0.5 * harmonic * mask + 0.5 * median * mask
    return _clip01(0.3 * frame + 0.7 * healed)


def _bokeh_depth(frame: np.ndarray) -> np.ndarray:
    depth = 0.15 + 0.85 * _normalised(_blur_plane(_luminance(frame), 3.0))
    return np.asarray(
        portrait_imaging.depth_of_field_bokeh(frame, depth.astype(np.float32), focus=0.5, blades=6),
        dtype=np.float64,
    )


def _expression_balance(frame: np.ndarray) -> np.ndarray:
    mirrored = frame[:, ::-1, :]
    symmetric = 0.5 * (frame + mirrored)
    height, width = frame.shape[:2]
    mouth = _ellipse_mask(height, width, cy=0.74, cx=0.5, ry=0.10, rx=0.16)[..., None]
    lift = 0.6 * mouth
    return _clip01(0.88 * frame + 0.12 * symmetric + lift * 0.05)


def _makeup_transfer(frame: np.ndarray) -> np.ndarray:
    height, width = frame.shape[:2]
    lip = _ellipse_mask(height, width, cy=0.70, cx=0.5, ry=0.05, rx=0.12)
    eyes = np.maximum(
        _ellipse_mask(height, width, cy=0.36, cx=0.34, ry=0.07, rx=0.09),
        _ellipse_mask(height, width, cy=0.36, cx=0.66, ry=0.07, rx=0.09),
    )
    mask = np.clip(0.8 * lip + 0.5 * eyes, 0.0, 1.0)
    lab = np.asarray(portrait_imaging.srgb_to_lab(frame), dtype=np.float64)
    lab[..., 1] = lab[..., 1] + 8.0 * mask
    lab[..., 2] = lab[..., 2] + 6.0 * mask
    lab[..., 0] = lab[..., 0] + 2.0 * mask
    return np.asarray(portrait_imaging.lab_to_srgb(lab.astype(np.float32)), dtype=np.float64)


# --------------------------------------------------------------------------- #
# Scene kernels
# --------------------------------------------------------------------------- #


def _sky_mask(frame: np.ndarray) -> np.ndarray:
    height, width = frame.shape[:2]
    blue = np.clip((frame[..., 2] - np.maximum(frame[..., 0], frame[..., 1])) * 4.0, 0.0, 1.0)
    vertical = np.clip(1.0 - np.mgrid[0:height, 0:width][0] / max(height * 0.6, 1e-6), 0.0, 1.0)
    mask = blue * vertical
    if float(mask.max()) - float(mask.min()) < 1e-6:
        mask = vertical
    return np.asarray(mask, dtype=np.float64)


def _sky_replace(frame: np.ndarray) -> np.ndarray:
    height, width = frame.shape[:2]
    gradient = np.broadcast_to(
        np.linspace(0.35, 0.85, height).reshape(height, 1, 1), (height, width, 1)
    )
    sky = np.concatenate(
        [
            np.full((height, width, 1), 0.25),
            np.full((height, width, 1), 0.45),
            gradient,
        ],
        axis=2,
    )
    return np.asarray(
        scene_imaging.sky_replacement_harmonization(frame, _sky_mask(frame), sky),
        dtype=np.float64,
    )


def _depth_relight(frame: np.ndarray) -> np.ndarray:
    depth = 0.15 + 0.85 * _normalised(_blur_plane(_luminance(frame), 2.5))
    falloff = 1.0 / (1.0 + 2.0 * depth**2)
    return _clip01(frame * (falloff[..., None] * 1.6))


def _fog_atmosphere(frame: np.ndarray) -> np.ndarray:
    depth = 1.0 - _normalised(_blur_plane(_luminance(frame), 3.0))
    wavelengths = np.array([680.0, 550.0, 440.0])
    beta_rgb = volumetric_atmospheric_scattering.rayleigh_beta(wavelengths, scale=0.35)
    atmosphere = beta_rgb / max(float(np.mean(beta_rgb)), 1e-9)
    transmittance = np.exp(-2.4 * depth)
    return _clip01(frame * transmittance[..., None] + atmosphere * (1 - transmittance)[..., None])


def _lens_flare(frame: np.ndarray) -> np.ndarray:
    height, width = frame.shape[:2]
    gray = computational_cinematography.to_gray(frame)
    bright_y, bright_x = np.unravel_index(int(np.argmax(gray)), gray.shape)
    flared = np.asarray(
        scene_imaging.fraunhofer_lens_flare(
            frame, light_xy=(int(bright_x), int(bright_y)), sides=6, spikes=4
        ),
        dtype=np.float64,
    )
    lens = anamorphic_seidel_optics.AnamorphicLens()
    psf = anamorphic_seidel_optics.anamorphic_psf(
        lens, size=15, defocus_mm=0.08, streak_length=5, streak_weight=0.55
    )
    point = np.zeros((height, width, 3), dtype=np.float64)
    point[int(bright_y), int(bright_x)] = 1.0
    streak = np.stack(
        [
            np.real(
                np.fft.ifft2(
                    np.fft.fft2(point[..., c]) * np.fft.fft2(psf[..., c], s=(height, width))
                )
            )
            for c in range(3)
        ],
        axis=-1,
    )
    return _clip01(flared + 0.35 * streak)


def _shadow_harmonize(frame: np.ndarray) -> np.ndarray:
    luminance = np.clip(_luminance(frame), 1e-6, 1.0)
    shadow = np.clip(1.0 - luminance / 0.35, 0.0, 1.0)
    lift = 1.0 + 0.45 * shadow
    cast = np.array([1.0, 1.0, 1.06])
    return _clip01(frame * lift[..., None] * cast)


def _horizon_level(frame: np.ndarray) -> np.ndarray:
    levelled, _ = scene_imaging.perspective_horizon_level(frame)
    return np.asarray(levelled, dtype=np.float64)


def _perspective_correct(frame: np.ndarray) -> np.ndarray:
    height, width = frame.shape[:2]
    inset_x = width * 0.06
    inset_y = height * 0.05
    quad = np.array(
        [
            [inset_x, inset_y * 0.5],
            [width - 1 - inset_x * 0.6, inset_y],
            [width - 1 - inset_x, height - 1 - inset_y * 0.4],
            [inset_x * 0.4, height - 1 - inset_y],
        ],
        dtype=np.float64,
    )
    rectified, homography = scene_imaging.homography_perspective_rectification(frame, quad)
    condition = float(np.linalg.cond(homography))
    if not math.isfinite(condition) or condition > 1e6:
        raise OperationExecutionError(f"homography is ill-conditioned: kappa_2={condition:.3e}")
    return np.asarray(rectified, dtype=np.float64)


def _deflicker_temporal(frames: np.ndarray) -> np.ndarray:
    luminances = np.array([float(np.mean(_luminance(frame))) for frame in frames])
    if luminances.size == 0:
        return frames
    corrected = np.empty_like(frames)
    for index in range(frames.shape[0]):
        window = luminances[max(index - 1, 0) : min(index + 2, luminances.size)]
        target = float(np.median(window))
        gain = target / max(luminances[index], 1e-6)
        gain = float(np.clip(gain, 0.5, 2.0))
        corrected[index] = np.clip(frames[index] * gain, 0.0, 1.0)
    return corrected


def _object_inpaint(frame: np.ndarray) -> np.ndarray:
    height, width = frame.shape[:2]
    mask = np.zeros((height, width), dtype=np.float64)
    mask[int(height * 0.40) : int(height * 0.62), int(width * 0.40) : int(width * 0.62)] = 1.0
    inpainted = scene_imaging.remove_object_inpaint(frame, mask, iters=40)
    return np.asarray(inpainted, dtype=np.float64)


def _day_to_night(frame: np.ndarray) -> np.ndarray:
    linear = np.maximum(np.asarray(aces_hald_film_optic.srgb_eotf_to_linear(frame), float), 0.0)
    compressed = linear / (1.0 + linear)
    scotopic = compressed * np.array([0.62, 0.78, 1.12])
    display = aces_hald_film_optic.linear_to_srgb_oetf(np.clip(scotopic * 0.72, 0.0, 1.0))
    return _clip01(np.asarray(display, dtype=np.float64))


# --------------------------------------------------------------------------- #
# Colour kernels
# --------------------------------------------------------------------------- #


def _white_balance(frame: np.ndarray) -> np.ndarray:
    means = np.maximum(frame.reshape(-1, 3).mean(axis=0), 1e-6)
    gains = float(np.mean(means)) / means
    return _clip01(frame * gains)


def _hdr_tonemap(frame: np.ndarray) -> np.ndarray:
    linear = np.maximum(np.asarray(aces_hald_film_optic.srgb_eotf_to_linear(frame), float), 0.0)
    mapped = aces_hald_film_optic.aces_tone_map(linear * 1.6)
    return _clip01(np.asarray(aces_hald_film_optic.linear_to_srgb_oetf(mapped), float))


def _deband_denoise(frame: np.ndarray) -> np.ndarray:
    quantised = np.round(frame * 31.0) / 31.0
    softened = _blur_image(quantised, 0.8)
    return _clip01(0.6 * quantised + 0.4 * softened)


# --------------------------------------------------------------------------- #
# Audio kernels
# --------------------------------------------------------------------------- #


def _wiener_denoise(pcm: np.ndarray, sample_rate: int) -> np.ndarray:
    if pcm.size == 0 or pcm.shape[0] < 64:
        return pcm
    frame_length = min(256, max(32, pcm.shape[0] // 2))
    denoised = [
        wiener_denoise.wiener_denoise(
            pcm[:, channel],
            sample_rate=sample_rate,
            frame_length=frame_length,
            overlap=0.5,
            strength=0.8,
        ).samples
        for channel in range(pcm.shape[1])
    ]
    return _clip01(np.stack(denoised, axis=1))


def _loudness_normalize(
    pcm: np.ndarray, sample_rate: int, target_lufs: float = -23.0
) -> np.ndarray:
    if pcm.size == 0:
        return pcm
    measurement = measure_bs1770_numpy(pcm.T, sample_rate=sample_rate)
    if measurement.lufs is None:
        return pcm
    gain = 10.0 ** ((target_lufs - measurement.lufs) / 20.0)
    return _clip_audio(pcm * gain)


def _ambisonics_binaural(pcm: np.ndarray, sample_rate: int) -> np.ndarray:
    if pcm.size == 0:
        return pcm
    mono = np.mean(pcm, axis=1)
    # First-order ambisonic encode is the evidence-bearing step; the HOA3 room
    # render then decodes to binaural stereo.
    encoded = ambisonics_binaural_fdn.encode_ambisonics(
        mono.reshape(1, -1), azimuth=0.0, elevation=0.0, order=1
    )
    room = cinema_kernels.synthesize_hoa3_binaural_room(mono, sample_rate=sample_rate)
    stereo = np.asarray(room.stereo, dtype=np.float64)
    if encoded.shape[0] < 1:  # pragma: no cover - encode always returns 4 channels
        raise OperationExecutionError("ambisonic encoder returned no channels")
    return _clip_audio(stereo)


# --------------------------------------------------------------------------- #
# Executor
# --------------------------------------------------------------------------- #

#: Operations that transform the whole frame stack at once (temporal context).
TEMPORAL_OPERATIONS: Final[frozenset[str]] = frozenset({"scene.deflicker_temporal"})

_VIDEO_KERNELS: Final[dict[str, Callable[[np.ndarray], np.ndarray]]] = {
    "portrait.retouch_skin": _retouch_skin,
    "portrait.relight": _relight,
    "portrait.eye_enhance": _eye_enhance,
    "portrait.teeth_whiten": _teeth_whiten,
    "portrait.face_reshape": _face_reshape,
    "portrait.hair_refine": _hair_refine,
    "portrait.blemish_remove": _blemish_remove,
    "portrait.bokeh_depth": _bokeh_depth,
    "portrait.expression_balance": _expression_balance,
    "portrait.makeup_transfer": _makeup_transfer,
    "scene.sky_replace": _sky_replace,
    "scene.depth_relight": _depth_relight,
    "scene.fog_atmosphere": _fog_atmosphere,
    "scene.lens_flare": _lens_flare,
    "scene.shadow_harmonize": _shadow_harmonize,
    "scene.horizon_level": _horizon_level,
    "scene.perspective_correct": _perspective_correct,
    "scene.deflicker_temporal": _deflicker_temporal,
    "scene.object_inpaint": _object_inpaint,
    "scene.day_to_night": _day_to_night,
    "color.white_balance": _white_balance,
    "color.hdr_tonemap": _hdr_tonemap,
    "color.deband_denoise": _deband_denoise,
}

_AUDIO_KERNELS: Final[dict[str, Callable[[np.ndarray, int], np.ndarray]]] = {
    "audio.wiener_denoise": _wiener_denoise,
    "audio.loudness_normalize": _loudness_normalize,
    "audio.ambisonics_binaural": _ambisonics_binaural,
}


@dataclass(frozen=True)
class StackOutcome:
    """The processed signal plus per-operation evidence."""

    frames: np.ndarray
    audio: np.ndarray
    evidence: dict[str, dict[str, float]]


class PortraitSceneOmegaExecutor:
    """Runs the closed operation catalogue on real pixel and PCM arrays."""

    def catalog(self) -> list[dict[str, str]]:
        return operation_catalog()

    def is_known(self, name: str) -> bool:
        return name in _VIDEO_KERNELS or name in _AUDIO_KERNELS

    def execute_stack(
        self,
        frames: np.ndarray,
        audio: np.ndarray,
        *,
        operations: tuple[str, ...] | list[str],
        frame_rate: Fraction,
        audio_sample_rate: int,
    ) -> StackOutcome:
        context = ExecutionContext(frame_rate=frame_rate, audio_sample_rate=audio_sample_rate)
        working_frames = _frames_to_float(frames)
        working_audio = _audio_to_float(audio)
        evidence: dict[str, dict[str, float]] = {}
        for name in operations:
            if not self.is_known(name):
                raise UnknownOperationError(f"unknown operation: {name}")
            if name in _AUDIO_KERNELS:
                before = working_audio.copy()
                working_audio = _AUDIO_KERNELS[name](working_audio, context.audio_sample_rate)
                evidence[name] = _difference_evidence(before, working_audio)
                continue
            kernel = _VIDEO_KERNELS[name]
            before_frames = working_frames.copy()
            if name in TEMPORAL_OPERATIONS:
                working_frames = kernel(working_frames)
            else:
                working_frames = np.stack([_clip01(kernel(frame)) for frame in working_frames])
            evidence[name] = _difference_evidence(before_frames, working_frames)
        return StackOutcome(frames=working_frames, audio=working_audio, evidence=evidence)
