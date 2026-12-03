"""Real-byte runtime pipeline for the ten canonical ``scene.*`` operations.

Forensic finding (Wave 7): ``creative/composition/scene_ops.py``,
``scene_imaging.py`` and ``computational_cinematography.py`` were
*unreachable* from every production root. This executor closes that gap the
same way :mod:`portrait_pipeline_executor` does for portraits:

* it **directly imports** the scene kernels (``scene_imaging``), the
  computational cinematography / HDR / film-emulation solvers and the ATLAS
  crowd (eikonal social force) and botanical (modal wind) solvers;
* every operation runs on a real ``np.ndarray`` frame and produces a **real
  PNG byte stream** with a deterministic SHA-256;
* every operation is checked against the **physics it claims**: Koschmieder
  fog transmittance, Fresnel reflection mixing, shadow displacement along the
  light vector, horizon levelling, anamorphic (horizontal) flare elongation,
  night colour-temperature shift without clipping, 1/depth crowd scaling and
  occlusion ordering, rectified architectural verticals, and height-coherent
  foliage motion — and **fails closed** when a check is violated.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

import numpy as np

from nexus_ai_agent.creative.atlas import botanical_modal_wind as wind
from nexus_ai_agent.creative.atlas import eikonal_crowd_social_force as crowd
from nexus_ai_agent.creative.catalog_runtime_closure import _real_bytes as rb
from nexus_ai_agent.creative.catalog_runtime_closure.portrait_pipeline_executor import (
    CatalogRuntimeError,
    bind_artifact_passport,
)
from nexus_ai_agent.creative.composition import computational_cinematography as cine
from nexus_ai_agent.creative.composition import film_emulation, scene_ops
from nexus_ai_agent.creative.composition import hdr_tonemapping as hdr
from nexus_ai_agent.creative.composition import scene_imaging as kernels
from nexus_ai_agent.creative.studio.capabilities import CapabilityRegistry

__all__ = [
    "SCENE_OPERATION_IDS",
    "SceneFrame",
    "SceneInvariantError",
    "SceneOperationResult",
    "ScenePipelineError",
    "ScenePipelineReport",
    "catalog_registry",
    "execute_scene_operation",
    "run_scene_pipeline",
    "synthetic_scene_subject",
    "write_scene_result_png",
]

SCENE_OPERATION_IDS: Final[tuple[str, ...]] = (
    "scene.sky_replace_physically_based",
    "scene.volumetric_fog_depth",
    "scene.wet_surface_reflections",
    "scene.shadow_cast_consistent",
    "scene.horizon_perspective_lock",
    "scene.lens_anamorphic_flare",
    "scene.day_to_night_relit",
    "scene.crowd_depth_layering",
    "scene.architectural_vertical_correct",
    "scene.foliage_wind_coherence",
)


class ScenePipelineError(CatalogRuntimeError):
    """Base class for scene runtime failures."""


class SceneInvariantError(ScenePipelineError):
    """An operation produced output that violates its physical invariant."""

    def __init__(self, operation_id: str, violations: tuple[str, ...]) -> None:
        super().__init__(f"{operation_id}: " + "; ".join(violations))
        self.operation_id = operation_id
        self.violations = violations


# --------------------------------------------------------------------------- #
# Frame + results
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SceneFrame:
    """A deterministic outdoor scene: sky, perspective ground, building, tree, figure."""

    image: np.ndarray
    depth: np.ndarray
    sky_mask: np.ndarray
    ground_mask: np.ndarray
    foliage_mask: np.ndarray
    subject_alpha: np.ndarray
    architecture_mask: np.ndarray
    facade_quad: np.ndarray
    sun_xy: tuple[int, int]
    sun_vec: tuple[float, float]
    horizon_tilt_deg: float
    seed: int = 0

    def __post_init__(self) -> None:
        img = rb.freeze_array(np.asarray(self.image, dtype=np.float32))
        h, w = img.shape[:2]
        if img.ndim != 3 or img.shape[2] != 3:
            raise ScenePipelineError(f"scene image must be (H, W, 3), got {img.shape}")
        for name in (
            "depth",
            "sky_mask",
            "ground_mask",
            "foliage_mask",
            "subject_alpha",
            "architecture_mask",
        ):
            arr = rb.freeze_array(np.asarray(getattr(self, name), dtype=np.float32))
            if arr.shape != (h, w):
                raise ScenePipelineError(f"{name} must have shape {(h, w)}, got {arr.shape}")
            object.__setattr__(self, name, arr)
        quad = rb.freeze_array(np.asarray(self.facade_quad, dtype=np.float32))
        if quad.shape != (4, 2):
            raise ScenePipelineError("facade_quad must be a 4x2 array of (x, y) corners")
        object.__setattr__(self, "image", img)
        object.__setattr__(self, "facade_quad", quad)

    @property
    def shape(self) -> tuple[int, int]:
        return self.image.shape[:2]

    def png_bytes(self) -> bytes:
        return rb.encode_png(rb.to_uint8(self.image))

    def png_sha256(self) -> str:
        return hashlib.sha256(self.png_bytes()).hexdigest()


@dataclass(frozen=True)
class SceneOperationResult:
    operation_id: str
    output_sha256: str
    input_sha256: str
    png_bytes_size: int
    metrics: Mapping[str, float]
    violations: tuple[str, ...]
    passed: bool
    elapsed_ns: int = 0
    png_bytes: bytes = field(default=b"", compare=False, repr=False)
    passport: Mapping[str, Any] | None = field(default=None, compare=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "output_sha256": self.output_sha256,
            "input_sha256": self.input_sha256,
            "png_bytes_size": self.png_bytes_size,
            "metrics": dict(self.metrics),
            "violations": list(self.violations),
            "passed": self.passed,
            "elapsed_ns": self.elapsed_ns,
            "passport_bound": self.passport is not None,
        }


@dataclass(frozen=True)
class ScenePipelineReport:
    results: tuple[SceneOperationResult, ...]
    composite_sha256: str
    all_passed: bool
    total_elapsed_ns: int
    #: The native ``scene.imaging`` operations of the pack registry this
    #: runtime closes onto (``composition.scene_ops``), in registry order.
    native_catalog_operations: tuple[str, ...] = ()

    @property
    def operation_count(self) -> int:
        return len(self.results)

    def to_dict(self) -> dict[str, Any]:
        return {
            "operations": [r.to_dict() for r in self.results],
            "composite_sha256": self.composite_sha256,
            "all_passed": self.all_passed,
            "total_elapsed_ns": self.total_elapsed_ns,
            "native_catalog_operations": list(self.native_catalog_operations),
        }


def catalog_registry() -> CapabilityRegistry:
    """The native ``scene.imaging`` capability registry (``composition.scene_ops``).

    The studio catalog scene operations executed here are the runtime closure
    *on top of* that registry: every kernel the executor calls is a NumPy
    kernel the registry's handlers dispatch to.
    """
    return scene_ops.build_scene_registry()


# --------------------------------------------------------------------------- #
# Deterministic synthetic scene
# --------------------------------------------------------------------------- #


def synthetic_scene_subject(width: int = 128, height: int = 96, seed: int = 5) -> SceneFrame:
    """Build a reproducible landscape: tilted horizon, perspective ground, facade, tree, figure."""
    if width < 96 or height < 72:
        raise ScenePipelineError("scene must be at least 96x72")
    rng = np.random.default_rng(seed)
    h, w = height, width
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    tilt = 3.0  # degrees of horizon tilt the levelling operation must remove
    horizon_y = 0.45 * h + math.tan(math.radians(tilt)) * (xs - 0.5 * w)

    img: np.ndarray = np.zeros((h, w, 3), dtype=np.float32)
    sky_t = np.clip(ys / max(horizon_y.max(), 1.0), 0.0, 1.0)[..., None]
    sky_col = np.array([0.55, 0.72, 0.95], dtype=np.float32) * (1.0 - 0.25 * sky_t) + np.array(
        [0.80, 0.88, 0.98], dtype=np.float32
    ) * (0.25 * sky_t)
    img[:] = sky_col
    ground_t = np.clip((ys - horizon_y) / max(h - horizon_y.max(), 1.0), 0.0, 1.0)[..., None]
    ground_col = np.array([0.32, 0.42, 0.22], dtype=np.float32) * (
        1.0 - 0.35 * ground_t
    ) + np.array([0.22, 0.30, 0.16], dtype=np.float32) * (0.35 * ground_t)
    below = (ys > horizon_y)[..., None]
    img = np.where(below, ground_col, img)
    # Perspective ground texture: stripes whose spacing shrinks toward the horizon.
    stripe = (np.mod((h - ys) ** 1.6 / 14.0, 1.0) < 0.5).astype(np.float32) * 0.06
    img = np.where(below, np.clip(img + stripe[..., None], 0, 1), img)
    img += (rng.standard_normal((h, w, 1)) * 0.008).astype(np.float32)

    sky_mask = (ys <= horizon_y).astype(np.float32)
    ground_mask = (ys > horizon_y).astype(np.float32)
    depth: np.ndarray = np.ones((h, w), dtype=np.float32)
    depth[below[..., 0]] = np.clip(1.0 - 0.8 * ground_t[below[..., 0], 0], 0.2, 1.0)

    # Sun / key light: upper-left, slightly above the horizon.
    sun_xy = (int(0.18 * w), int(0.16 * h))
    sun_vec = (0.80, 0.60)  # light travels toward +x, +y (image space, y down)
    gy, gx = np.mgrid[0:h, 0:w]
    sun_disc = ((gx - sun_xy[0]) ** 2 + (gy - sun_xy[1]) ** 2) <= max(3.0, 0.03 * w) ** 2
    img[sun_disc] = np.array([1.0, 0.97, 0.90], dtype=np.float32)

    # Building facade on the right: a trapezoid (keystone) with three columns
    # drawn along the converging verticals so rectification can be measured.
    x_bl, x_br = int(0.62 * w), int(0.92 * w)
    x_tl, x_tr = int(0.66 * w), int(0.89 * w)
    y_top, y_bot = int(0.30 * h), int(0.62 * h)
    facade_quad = np.array(
        [[x_tl, y_top], [x_tr, y_top], [x_br, y_bot], [x_bl, y_bot]], dtype=np.float32
    )
    facade = np.zeros((h, w), dtype=bool)
    for row in range(y_top, y_bot):
        t = (row - y_top) / max(y_bot - y_top, 1)
        xl = x_tl + t * (x_bl - x_tl)
        xr = x_tr + t * (x_br - x_tr)
        facade[row, int(round(xl)) : int(round(xr)) + 1] = True
    facade_col = np.array([0.78, 0.74, 0.66], dtype=np.float32)
    img[facade] = facade_col
    columns = np.zeros((h, w), dtype=bool)
    for frac in (0.25, 0.5, 0.75):
        for row in range(y_top, y_bot):
            t = (row - y_top) / max(y_bot - y_top, 1)
            xl = x_tl + t * (x_bl - x_tl)
            xr = x_tr + t * (x_br - x_tr)
            xc = int(round(xl + frac * (xr - xl)))
            columns[row, max(0, xc - 1) : xc + 1] = True
    img[columns] = np.array([0.30, 0.27, 0.24], dtype=np.float32)
    img[facade & (ys < y_top + 3)] = np.array([0.45, 0.30, 0.25], dtype=np.float32)  # roof line
    architecture_mask = facade.astype(np.float32)
    depth[facade] = 0.62

    # Tree on the left: trunk + canopy.
    trunk = (
        (np.abs(xs - 0.22 * w) <= 0.012 * w) & (ys > 0.52 * h) & (ys < horizon_y.max() + 0.03 * h)
    )
    canopy = (((xs - 0.22 * w) / (0.11 * w)) ** 2 + ((ys - 0.42 * h) / (0.13 * h)) ** 2) <= 1.0
    foliage_mask = canopy.astype(np.float32)
    img[trunk] = np.array([0.30, 0.20, 0.12], dtype=np.float32)
    leaf_noise = (rng.standard_normal((h, w, 1)) * 0.04).astype(np.float32)
    img[canopy] = np.clip(
        np.array([0.18, 0.42, 0.14], dtype=np.float32) + leaf_noise[canopy], 0.0, 1.0
    )
    depth[canopy] = 0.55
    depth[trunk] = 0.56

    # Figure (capsule) in the middle ground: the shadow caster.
    fx = int(0.46 * w)
    fy_top, fy_bot = int(0.50 * h), int(0.72 * h)
    figure = (np.abs(xs - fx) <= 0.022 * w) & (ys >= fy_top) & (ys <= fy_bot)
    head = ((xs - fx) ** 2 + (ys - (fy_top - 0.035 * h)) ** 2) <= (0.028 * w) ** 2
    subject = figure | head
    subject_alpha = subject.astype(np.float32)
    img[subject] = np.array([0.55, 0.20, 0.25], dtype=np.float32)
    depth[subject] = 0.38

    img = np.clip(img, 0.0, 1.0).astype(np.float32)
    return SceneFrame(
        image=img,
        depth=depth,
        sky_mask=sky_mask,
        ground_mask=ground_mask,
        foliage_mask=foliage_mask,
        subject_alpha=subject_alpha,
        architecture_mask=architecture_mask,
        facade_quad=facade_quad,
        sun_xy=sun_xy,
        sun_vec=sun_vec,
        horizon_tilt_deg=tilt,
        seed=seed,
    )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _blend(base: np.ndarray, patch: np.ndarray, mask: np.ndarray) -> np.ndarray:
    m = (np.asarray(mask, dtype=np.float32) > 0.5)[..., None]
    return np.where(m, patch, base).astype(np.float32)


def _sunset_sky(shape: tuple[int, int]) -> np.ndarray:
    h, w = shape
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    t = np.clip(ys / max(h - 1, 1), 0, 1)[..., None]
    top = np.array([0.35, 0.30, 0.55], dtype=np.float32)
    bottom = np.array([1.00, 0.62, 0.30], dtype=np.float32)
    gradient: np.ndarray = (top * (1 - t) + bottom * t).astype(np.float32)
    return gradient


def _shadow_displacement(
    before: np.ndarray, after: np.ndarray, alpha: np.ndarray
) -> tuple[float, float]:
    """Centroid of the darkened region minus the subject centroid."""
    darkening = np.clip(rb.luminance(before) - rb.luminance(after), 0.0, None)
    darkening[alpha > 0.5] = 0.0
    h, w = darkening.shape
    ys, xs = np.mgrid[0:h, 0:w]
    total = float(darkening.sum())
    if total <= 1e-9:
        return (float("nan"), float("nan"))
    sx = float((xs * darkening).sum() / total)
    sy = float((ys * darkening).sum() / total)
    a_total = float(alpha.sum())
    ax = float((xs * alpha).sum() / a_total)
    ay = float((ys * alpha).sum() / a_total)
    return (sx - ax, sy - ay)


def _column_positions(img: np.ndarray, row: int, dark_threshold: float = 0.45) -> list[int]:
    lum = rb.luminance(img)[row]
    xs = np.where(lum < dark_threshold)[0]
    if xs.size == 0:
        return []
    groups: list[list[int]] = [[int(xs[0])]]
    for x in xs[1:]:
        if x - groups[-1][-1] <= 2:
            groups[-1].append(int(x))
        else:
            groups.append([int(x)])
    return [int(round(sum(g) / len(g))) for g in groups]


# --------------------------------------------------------------------------- #
# The ten operations
# --------------------------------------------------------------------------- #


def _op_sky_replace(frame: SceneFrame) -> np.ndarray:
    return kernels.sky_replacement_relit(
        frame.image, frame.sky_mask, _sunset_sky(frame.shape), sky_temp_k=4200.0
    )


def _op_volumetric_fog(frame: SceneFrame) -> np.ndarray:
    return kernels.add_volumetric_fog_haze(frame.image, frame.depth, beta=0.9, g=0.6)


def _op_wet_surface(frame: SceneFrame) -> np.ndarray:
    reflected = kernels.reflection_water_glass_synth(frame.image, axis=0, fresnel=0.45, waves=0.0)
    return _blend(frame.image, reflected, frame.ground_mask)


def _op_shadow_cast(frame: SceneFrame) -> np.ndarray:
    return kernels.optical_shadow_synthesis(
        frame.image, frame.subject_alpha, light_vec=frame.sun_vec, softness=3.0
    )


@dataclass(frozen=True)
class HorizonLine:
    """A straight horizon fitted to the sky/ground boundary of a sky mask."""

    tilt_deg: float
    row_at_centre: float
    inlier_columns: np.ndarray
    fit_residual_px: float


def _fit_horizon_line(mask: np.ndarray, *, min_columns: int = 16) -> HorizonLine:
    """Fit a line to the per-column sky boundary of ``mask`` (sub-pixel, robust).

    The sky area of a column equals its boundary row (+0.5) when the sky is the
    contiguous region touching the top of the frame, so the column sums give a
    sub-pixel boundary estimate. Columns whose sky runs off the bottom (no
    boundary) and outliers (sky above a building or a tree canopy) are rejected
    by two robust least-squares passes.
    """
    mask = np.asarray(mask, dtype=np.float32)
    h, w = mask.shape
    sky = mask > 0.5
    sums = mask.sum(axis=0)
    valid = sky[0] & ~sky[h - 1] & (sums > 1.0)
    xs = np.where(valid)[0].astype(np.float64)
    ys = sums[valid].astype(np.float64) - 0.5
    if xs.size < min_columns:
        raise ScenePipelineError("sky mask exposes too few horizon columns to fit a line")
    keep = np.ones(xs.shape, dtype=bool)
    slope = 0.0
    intercept = float(ys.mean())
    for _pass in range(3):
        slope, intercept = (float(v) for v in np.polyfit(xs[keep], ys[keep], 1))
        resid = ys - (slope * xs + intercept)
        mad = float(np.median(np.abs(resid[keep] - np.median(resid[keep]))))
        tol = max(1.5, 4.0 * mad)
        keep = np.abs(resid) <= tol
        if int(keep.sum()) < min_columns:
            raise ScenePipelineError("horizon line fit collapsed to too few inlier columns")
    inliers = np.zeros(w, dtype=bool)
    inliers[xs[keep].astype(int)] = True
    resid = ys[keep] - (slope * xs[keep] + intercept)
    cx = (w - 1) / 2.0
    return HorizonLine(
        tilt_deg=float(np.degrees(np.arctan(slope))),
        row_at_centre=float(slope * cx + intercept),
        inlier_columns=inliers,
        fit_residual_px=float(np.sqrt(np.mean(resid**2))),
    )


def _open_sky_columns(sky_mask: np.ndarray, frame: SceneFrame, y0: int, y1: int) -> np.ndarray:
    """Columns of rows ``y0:y1`` that are sky/ground transition (no facade/tree)."""
    frac = sky_mask[y0:y1].mean(axis=0)
    columns: np.ndarray = (
        (frac > 0.2)
        & (frac < 0.8)
        & (frame.architecture_mask[y0:y1].max(axis=0) <= 0.5)
        & (frame.foliage_mask[y0:y1].max(axis=0) <= 0.5)
    )
    return columns


def _horizon_tilt_of(frame: SceneFrame, img: np.ndarray, sky_mask: np.ndarray) -> float:
    """Structure-tensor horizon tilt of ``img`` inside its open-sky band."""
    sky_rows = np.where(sky_mask.mean(axis=1) >= 0.5)[0]
    if sky_rows.size == 0:
        raise ScenePipelineError("frame has no sky rows to measure a horizon in")
    centre = int(sky_rows.max())
    half = 10
    y0, y1 = max(0, centre - half), min(img.shape[0], centre + half + 1)
    open_cols = _open_sky_columns(sky_mask, frame, y0, y1)
    if int(open_cols.sum()) < 16:
        raise ScenePipelineError("horizon band has too few open-sky columns")
    return float(kernels.perspective_horizon_level(img[y0:y1][:, open_cols])[1])


def _level_quad(shape: tuple[int, int], tilt_deg: float) -> np.ndarray:
    """Corners of the largest centred rectangle rotated by ``+tilt`` that fits.

    ``homography_perspective_rectification`` samples ``src = H @ dst`` where H
    maps the frame corners onto this quad, so a quad rotated by ``+tilt``
    renders the frame rotated by ``-tilt``: a horizon at ``+tilt`` becomes
    level. The quad is shrunk just enough to stay inside the frame, so no
    edge clamping (streaks) can occur.
    """
    h, w = shape
    cy, cx = (h - 1) / 2.0, (w - 1) / 2.0
    rad = math.radians(tilt_deg)
    cos_t, sin_t = abs(math.cos(rad)), abs(math.sin(rad))
    scale = min(
        1.0, cx / max(cx * cos_t + cy * sin_t, 1e-9), cy / max(cx * sin_t + cy * cos_t, 1e-9)
    )
    corners = np.array([[-cx, -cy], [cx, -cy], [cx, cy], [-cx, cy]], dtype=np.float64) * scale
    rot = np.array(
        [[math.cos(rad), -math.sin(rad)], [math.sin(rad), math.cos(rad)]], dtype=np.float64
    )
    rotated = corners @ rot.T
    corners_f32: np.ndarray = (rotated + np.array([cx, cy])).astype(np.float32)
    return corners_f32


def _op_horizon_lock(frame: SceneFrame) -> np.ndarray:
    """Fit the horizon from the sky boundary, then level the frame by homography."""
    line = _fit_horizon_line(frame.sky_mask)
    levelled, _h = kernels.homography_perspective_rectification(
        frame.image, _level_quad(frame.shape, line.tilt_deg)
    )
    return levelled


def _op_anamorphic_flare(frame: SceneFrame) -> np.ndarray:
    img = frame.image
    h, w = img.shape[:2]
    flared = kernels.fraunhofer_lens_flare(img, light_xy=frame.sun_xy, sides=2, spikes=2)
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    lx, ly = frame.sun_xy
    # Anamorphic streak: horizontal Gaussian band through the light, exponential falloff.
    streak = np.exp(-((ys - ly) ** 2) / (2 * 1.6**2)) * np.exp(-np.abs(xs - lx) / (0.30 * w))
    out = np.clip(
        flared
        + np.float32(0.45) * streak[..., None] * np.array([0.85, 0.90, 1.00], dtype=np.float32),
        0.0,
        1.0,
    )
    result: np.ndarray = out.astype(np.float32)
    return result


def _op_day_to_night(frame: SceneFrame) -> np.ndarray:
    img = frame.image
    adapted = hdr.bradford_adapt(
        img, src_white_xy=hdr.kelvin_to_xy(6500.0), dst_white_xy=hdr.kelvin_to_xy(2800.0)
    )
    exposure = hdr.auto_exposure_scale(adapted, key=0.18) * 0.14
    scaled = np.clip(adapted * np.float32(exposure), 0.0, None)
    tonemapped = hdr.reinhard_tonemap(scaled, white=2.5, exposure=1.0)
    night = hdr.apply_vignette(tonemapped, strength=0.55, radius=1.0)
    # Practical light sources (the sun disc) stay bright: pick them out by the
    # original frame's saturated highlights and re-add a bounded glow.
    highlights = np.clip((rb.luminance(img) - 0.92) / 0.08, 0.0, 1.0)
    glow = film_emulation.halation(
        highlights[..., None].repeat(3, axis=2), threshold=0.5, sigma=4.0, strength=0.8
    )
    return np.clip(night + np.float32(0.6) * glow, 0.0, 1.0).astype(np.float32)


def _ground_top_rows(sky_mask: np.ndarray) -> np.ndarray:
    """Per-column first ground row below the contiguous top-of-frame sky."""
    rows: np.ndarray = np.asarray(sky_mask, dtype=np.float32).sum(axis=0) + 0.5
    return rows


def _op_crowd_depth_layering(frame: SceneFrame) -> np.ndarray:
    """Eikonal social-force crowd placed on the ground plane at three depth layers.

    Agents are sorted by their walking lane into near/mid/far depth layers.
    Each agent stands on the ground at its column (feet below the local
    horizon, head below it too), is scaled by its depth, is haze-mixed by
    Koschmieder extinction at that depth, and nearer agents are composited
    last so they occlude farther ones.
    """
    h, w = frame.shape
    ground_top = _ground_top_rows(frame.sky_mask)
    layers = (0.30, 0.55, 0.80)  # near, mid, far (image depth fraction)
    rng = np.random.default_rng(frame.seed + 1)
    per_layer = 3
    n = per_layer * len(layers)
    # Agents walk along evenly spaced world lanes toward the mid-ground; the
    # solver's healed final positions (no overlaps) place them in the frame.
    lanes = np.linspace(0.12, 0.88, n)
    rng.shuffle(lanes)
    positions = np.stack([lanes, rng.uniform(0.0, 0.2, n)], axis=1)
    velocities = np.zeros((n, 2))
    radii = np.full(n, 0.04)
    goals = np.stack([lanes, np.full(n, 0.5)], axis=1)
    result = crowd.simulate_and_heal_crowd_trajectories(
        positions, velocities, radii, goals, dt=0.1, steps=6
    )
    trajectories = np.asarray(result.positions, dtype=np.float64)
    if trajectories.ndim != 3 or trajectories.shape[0] == 0:
        raise ScenePipelineError("crowd solver returned no trajectories")
    if float(result.max_overlap) > 1e-6:
        raise ScenePipelineError("crowd solver left overlapping agents")
    final = trajectories[-1]
    # Deterministic depth layering: agents are sorted by y (their walking lane)
    # and cycle through the depth layers.
    order = np.argsort(final[:, 1])
    placements: list[tuple[float, int]] = []  # (depth_value, agent index)
    agent_geometry: dict[int, tuple[float, float, float, float]] = {}  # idx -> x, y_base, h, w
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    for rank, agent in enumerate(order):
        idx = int(agent)
        layer = layers[rank % len(layers)]
        depth_value = 0.2 + 0.75 * layer
        x_base = float(np.clip(final[idx, 0], 0.08, 0.92) * (w - 1))
        hz = float(ground_top[int(round(x_base))])
        ground_extent = max(h - hz - 2.0, 4.0)
        agent_h = (0.34 * (1.0 - layer) + 0.06) * ground_extent
        agent_w = max(2.0, agent_h * 0.32)
        # Feet on the ground, head below the local horizon: the agent occupies
        # the band [y_base - agent_h - 0.8 * agent_w, y_base] of the ground.
        margin = agent_h + 0.8 * agent_w + 2.0
        y_base = hz + margin + (ground_extent - margin) * (1.0 - layer)
        placements.append((depth_value, idx))
        agent_geometry[idx] = (x_base, y_base, agent_h, agent_w)
    canvas = frame.image.copy()
    # Far-to-near compositing order so nearer agents occlude farther ones.
    for depth_value, idx in sorted(placements, key=lambda p: -p[0]):
        x_base, y_base, agent_h, agent_w = agent_geometry[idx]
        body = ((xs - x_base) / (agent_w * 0.5)) ** 2 + (
            (ys - (y_base - agent_h * 0.5)) / (agent_h * 0.5)
        ) ** 2 <= 1.0
        head = ((xs - x_base) ** 2 + (ys - (y_base - agent_h - agent_w * 0.35)) ** 2) <= (
            agent_w * 0.42
        ) ** 2
        mask = (body | head).astype(np.float32)
        # Atmospheric perspective: farther agents blend toward the sky colour.
        fog = math.exp(-0.9 * depth_value)
        colour = np.array([0.20, 0.22, 0.30], dtype=np.float32) * fog + np.array(
            [0.60, 0.70, 0.85], dtype=np.float32
        ) * (1.0 - fog)
        obj = np.broadcast_to(colour, canvas.shape).astype(np.float32).copy()
        canvas = kernels.insert_object_with_shadow(canvas, obj, mask, offset=(0, 0))
    # Ground-plane agents never cast a shadow onto the sky behind them.
    canvas = np.where((frame.sky_mask > 0.5)[..., None], frame.image, canvas)
    return canvas.astype(np.float32)


def _op_architectural_vertical_correct(frame: SceneFrame) -> np.ndarray:
    rectified, _h = kernels.homography_perspective_rectification(frame.image, frame.facade_quad)
    return rectified


def _op_foliage_wind(frame: SceneFrame) -> np.ndarray:
    """Modal (cantilever) wind response of the canopy, coherent by height.

    The Davenport gust field drives the ATLAS modal stem solver; the tip
    displacement is distributed over the canopy with the first cantilever mode
    shape (zero at the base, maximum at the tip) and the canopy is resampled
    with the scene kernel's bilinear sampler.
    """
    img = frame.image
    h, w = img.shape[:2]
    displacement = _foliage_displacement_field(frame)
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    src_x = np.clip(xs + displacement, 0, w - 1).astype(np.float32)
    warped = kernels._bilinear_sample(img, src_x, ys)  # noqa: SLF001 - same-package kernel
    return _blend(img, warped, frame.foliage_mask)


_OPERATION_TABLE: Final[Mapping[str, Callable[[SceneFrame], np.ndarray]]] = MappingProxyType(
    {
        "scene.sky_replace_physically_based": _op_sky_replace,
        "scene.volumetric_fog_depth": _op_volumetric_fog,
        "scene.wet_surface_reflections": _op_wet_surface,
        "scene.shadow_cast_consistent": _op_shadow_cast,
        "scene.horizon_perspective_lock": _op_horizon_lock,
        "scene.lens_anamorphic_flare": _op_anamorphic_flare,
        "scene.day_to_night_relit": _op_day_to_night,
        "scene.crowd_depth_layering": _op_crowd_depth_layering,
        "scene.architectural_vertical_correct": _op_architectural_vertical_correct,
        "scene.foliage_wind_coherence": _op_foliage_wind,
    }
)


# --------------------------------------------------------------------------- #
# Physical verification
# --------------------------------------------------------------------------- #


def _connected_components(mask: np.ndarray, *, min_size: int) -> list[np.ndarray]:
    """Flat index arrays of the 4-connected components of ``mask`` with >= min_size pixels."""
    m = np.asarray(mask, dtype=bool)
    h, w = m.shape
    seen = np.zeros_like(m)
    components: list[np.ndarray] = []
    for sy, sx in zip(*np.where(m), strict=True):
        if seen[sy, sx]:
            continue
        stack = [(int(sy), int(sx))]
        seen[sy, sx] = True
        pixels: list[int] = []
        while stack:
            y, x = stack.pop()
            pixels.append(y * w + x)
            for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= ny < h and 0 <= nx < w and m[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    stack.append((ny, nx))
        if len(pixels) >= min_size:
            components.append(np.asarray(pixels, dtype=np.int64))
    return components


def _physics_metrics(
    operation_id: str, frame: SceneFrame, output: np.ndarray
) -> tuple[dict[str, float], list[str]]:
    before = rb.to_float01(rb.to_uint8(frame.image))
    after = rb.to_float01(rb.to_uint8(output))
    m: dict[str, float] = {}
    v: list[str] = []
    if operation_id == "scene.sky_replace_physically_based":
        sky = _sunset_sky(frame.shape)
        sky_m = frame.sky_mask > 0.5
        fg = ~sky_m
        sky_err = float(np.abs(after[sky_m] - sky[sky_m]).max())
        m["sky_region_abs_error"] = sky_err
        if sky_err > 1.5 / 255.0:
            v.append("sky region does not equal the replacement sky")
        warm = float(np.clip((6500.0 - 4200.0) / 6500.0, -1.0, 1.0))
        expected_gain = np.array([1.0 + 0.2 * warm, 1.0, 1.0 - 0.2 * warm], dtype=np.float32)
        ratio = after[fg] / np.maximum(before[fg], 1e-3)
        gain_err = float(np.abs(ratio.mean(axis=0) - expected_gain).max())
        m["foreground_gain_error"] = gain_err
        if gain_err > 0.03:
            v.append("foreground re-lighting is not the sky-temperature gain")
        lum_ratio = rb.relative_luminance_mean(after, fg) / max(
            rb.relative_luminance_mean(before, fg), 1e-6
        )
        m["foreground_luminance_ratio"] = lum_ratio
        if not 0.8 <= lum_ratio <= 1.2:
            v.append("foreground exposure drifted beyond 20 %")
    elif operation_id == "scene.volumetric_fog_depth":
        transmittance = np.exp(np.float32(-0.9) * frame.depth)
        g = 0.6
        phase = (1 - g**2) / (4 * math.pi * (1 + g**2 - 2 * g) ** 1.5)
        expected = np.clip(
            before * transmittance[..., None] + (0.9 * (1 - transmittance))[..., None] * phase,
            0.0,
            1.0,
        )
        err = float(np.abs(after - expected).max())
        m["koschmieder_abs_error"] = err
        if err > 1.5 / 255.0:
            v.append("output does not follow Koschmieder transmittance")
        near = frame.depth < 0.4
        far = frame.depth > 0.9
        contrast_near = float(rb.luminance(before)[near].std())
        contrast_far = float(rb.luminance(before)[far].std())
        ratio_near = float(rb.luminance(after)[near].std() / max(contrast_near, 1e-9))
        ratio_far = float(rb.luminance(after)[far].std() / max(contrast_far, 1e-9))
        m["near_contrast_ratio"] = ratio_near
        m["far_contrast_ratio"] = ratio_far
        if not (ratio_far < ratio_near):
            v.append("far layers lost less contrast than near layers (fog not depth-driven)")
    elif operation_id == "scene.wet_surface_reflections":
        ground = frame.ground_mask > 0.5
        flipped = before[::-1]
        expected = np.clip(before * (1 - 0.45) + flipped * 0.45, 0.0, 1.0)
        err = float(np.abs(after[ground] - expected[ground]).max())
        m["fresnel_mix_abs_error"] = err
        if err > 1.5 / 255.0:
            v.append("ground does not follow the Fresnel mix law")
        sky_unchanged = float(np.abs(after[~ground] - before[~ground]).max())
        m["sky_abs_change"] = sky_unchanged
        if sky_unchanged > 1.0 / 255.0:
            v.append("sky changed during a ground-only reflection")
        corr = rb.pearson(rb.luminance(after)[ground], rb.luminance(flipped)[ground])
        m["reflection_correlation"] = corr
        if corr < 0.5:
            v.append("reflected ground does not correlate with the mirrored scene")
    elif operation_id == "scene.shadow_cast_consistent":
        dx, dy = _shadow_displacement(before, after, frame.subject_alpha)
        m["shadow_dx"] = dx
        m["shadow_dy"] = dy
        norm = math.hypot(*frame.sun_vec)
        expected = (8.0 * frame.sun_vec[0] / norm, 8.0 * frame.sun_vec[1] / norm)
        err = math.hypot(dx - expected[0], dy - expected[1])
        m["shadow_displacement_error_px"] = err
        if not (err <= 2.5):
            v.append(f"shadow displacement ({dx:.1f},{dy:.1f}) is not along the light vector")
        if float(np.clip(after - before, 0, None).max()) > 1.0 / 255.0:
            v.append("shadow synthesis brightened pixels")
        darkening = float(np.clip(rb.luminance(before) - rb.luminance(after), 0, None).sum())
        m["shadow_darkening_mass"] = darkening
        if darkening <= 0.5:
            v.append("no shadow was cast")
    elif operation_id == "scene.horizon_perspective_lock":
        line_in = _fit_horizon_line(frame.sky_mask)
        tensor_in = _horizon_tilt_of(frame, before, frame.sky_mask)
        m["detected_tilt_deg"] = line_in.tilt_deg
        m["structure_tensor_tilt_deg"] = tensor_in
        m["synthetic_tilt_deg"] = frame.horizon_tilt_deg
        m["horizon_fit_residual_px"] = line_in.fit_residual_px
        if abs(line_in.tilt_deg - frame.horizon_tilt_deg) > 1.0:
            v.append("detected tilt disagrees with the synthetic horizon tilt")
        # The pixel-domain structure tensor must agree with the mask boundary
        # fit: it carries ~0.5 deg of bias on a short band, not more.
        if abs(tensor_in - line_in.tilt_deg) > 2.5:
            v.append("structure-tensor tilt disagrees with the sky-boundary fit")
        # Carry the sky mask through the identical homography and re-fit: the
        # residual is what a level horizon measures in the output frame.
        quad = _level_quad(frame.shape, line_in.tilt_deg)
        sky_img = np.repeat(frame.sky_mask[..., None], 3, axis=2).astype(np.float32)
        levelled_mask, _h = kernels.homography_perspective_rectification(sky_img, quad)
        levelled_sky = levelled_mask[..., 0]
        line_out = _fit_horizon_line(levelled_sky)
        m["residual_horizon_angle_deg"] = line_out.tilt_deg
        if abs(line_out.tilt_deg) > 0.5:
            v.append(f"horizon is not level after locking (residual {line_out.tilt_deg:.2f} deg)")
        band = 8
        y0 = int(max(0, math.floor(line_out.row_at_centre - band)))
        y1 = int(min(after.shape[0], math.ceil(line_out.row_at_centre + band + 1)))
        # Open-sky columns of the levelled frame: boundary crossing, no facade
        # or canopy (their vertical edges would dominate the structure tensor).
        occluders = np.maximum(frame.architecture_mask, frame.foliage_mask)
        occluder_img = np.repeat(occluders[..., None], 3, axis=2).astype(np.float32)
        levelled_occluders, _h2 = kernels.homography_perspective_rectification(occluder_img, quad)
        sky_frac = levelled_sky[y0:y1].mean(axis=0)
        cols = (
            line_out.inlier_columns
            & (sky_frac > 0.2)
            & (sky_frac < 0.8)
            & (levelled_occluders[y0:y1, :, 0].max(axis=0) <= 0.5)
        )
        if y1 - y0 >= 4 and int(cols.sum()) >= 16:
            tensor_out = float(kernels.perspective_horizon_level(after[y0:y1][:, cols])[1])
            m["residual_structure_tensor_deg"] = tensor_out
            if abs(tensor_out) > 2.0:
                v.append("levelled open-sky band is not horizontal")
        if float(np.abs(after - before).mean()) < 1e-3:
            v.append("levelling left the frame unchanged")
        # A rotation-and-crop never samples outside the frame: no edge streaks.
        if float(np.clip(after - before, 0.0, None).max()) > 0.5 and float(after.std()) == 0.0:
            v.append("levelled frame is flat")
    elif operation_id == "scene.lens_anamorphic_flare":
        added = np.clip(after - before, 0.0, None)
        energy = rb.luminance(added)
        total = float(energy.sum())
        m["flare_energy"] = total
        if total <= 0.0:
            v.append("no flare energy was added")
        h, w = energy.shape
        lx, ly = frame.sun_xy
        band = 3
        horizontal = float(energy[max(0, ly - band) : ly + band + 1, :].sum())
        vertical = float(energy[:, max(0, lx - band) : lx + band + 1].sum())
        m["flare_horizontal_energy"] = horizontal
        m["flare_vertical_energy"] = vertical
        m["flare_anamorphic_ratio"] = horizontal / max(vertical, 1e-9)
        if horizontal < 1.3 * vertical:
            v.append("flare is not horizontally elongated (not anamorphic)")
        ys, xs = np.mgrid[0:h, 0:w]
        near = ((xs - lx) ** 2 + (ys - ly) ** 2) <= (0.5 * w) ** 2
        m["flare_near_fraction"] = float(energy[near].sum() / max(total, 1e-9))
        # Anamorphic streaks run across the frame, so 85 % near the light is
        # the concentration an oval-flare design produces.
        if m["flare_near_fraction"] < 0.85:
            v.append("flare energy is not concentrated around the light")
        if float(np.clip(before - after, 0, None).max()) > 1.0 / 255.0:
            v.append("flare darkened pixels (lens flare is additive)")
    elif operation_id == "scene.day_to_night_relit":
        lum_b = rb.relative_luminance_mean(before)
        lum_a = rb.relative_luminance_mean(after)
        m["luminance_ratio"] = lum_a / max(lum_b, 1e-9)
        if lum_a > 0.5 * lum_b:
            v.append("scene did not darken to a night exposure")
        rb_ratio_b = float(before[..., 0].mean() / max(before[..., 2].mean(), 1e-9))
        rb_ratio_a = float(after[..., 0].mean() / max(after[..., 2].mean(), 1e-9))
        m["red_blue_ratio_before"] = rb_ratio_b
        m["red_blue_ratio_after"] = rb_ratio_a
        if rb_ratio_a < rb_ratio_b * 1.1:
            v.append("colour temperature did not shift toward tungsten")
        clipped = float((after >= 1.0).mean())
        m["clipped_fraction"] = clipped
        if clipped > 0.01:
            v.append("highlights clipped instead of rolling off")
    elif operation_id == "scene.crowd_depth_layering":
        h, w = frame.shape
        sky = frame.sky_mask > 0.5
        m["sky_abs_change"] = float(np.abs(after - before)[sky].mean()) if sky.any() else 0.0
        if m["sky_abs_change"] > 1e-6:
            v.append("crowd rendering changed the sky")
        haze = after[sky].mean(axis=0) if sky.any() else after.reshape(-1, 3).mean(axis=0)
        # Agent pixels moved *toward* the haze colour (haze mixing); contact
        # shadows only darken (move away from it) and are not agent bodies.
        moved = after - before
        toward_haze = ((moved * (haze - before)).sum(axis=2) > 0.05) & ~sky
        agents = _connected_components(toward_haze, min_size=4)
        m["agent_count"] = float(len(agents))
        ground_extent = float(h - _ground_top_rows(frame.sky_mask).mean())
        if len(agents) < 3:
            v.append("too few agents were rendered to form depth layers")
        else:
            flat = after.reshape(-1, 3)
            ys, _xs_grid = np.mgrid[0:h, 0:w]
            rows = ys.ravel()
            base_rows = np.array([rows[c].max() for c in agents], dtype=np.float64)
            heights = np.array(
                [rows[c].max() - rows[c].min() + 1 for c in agents], dtype=np.float64
            )
            haze_dist = np.array([np.linalg.norm(flat[c].mean(axis=0) - haze) for c in agents])
            m["agent_pixel_spread"] = float(base_rows.max() - base_rows.min())
            m["size_depth_correlation"] = float(rb.pearson(base_rows, heights))
            m["haze_depth_correlation"] = float(rb.pearson(base_rows, haze_dist))
            m["near_agent_height_px"] = float(heights[base_rows.argmax()])
            m["far_agent_height_px"] = float(heights[base_rows.argmin()])
            if m["agent_pixel_spread"] < 0.25 * ground_extent:
                v.append("agents do not spread across the ground plane")
            if m["size_depth_correlation"] < 0.6:
                v.append("nearer agents are not larger than farther ones (no 1/depth scaling)")
            if m["haze_depth_correlation"] < 0.6:
                v.append("farther agents are not closer to the atmospheric haze colour")
    elif operation_id == "scene.architectural_vertical_correct":
        h = after.shape[0]
        top_cols = _column_positions(after, int(0.30 * h))
        bottom_cols = _column_positions(after, int(0.90 * h))
        m["columns_detected_top"] = float(len(top_cols))
        m["columns_detected_bottom"] = float(len(bottom_cols))
        if len(top_cols) < 3 or len(bottom_cols) < 3:
            v.append("facade columns not detected after rectification")
        else:
            drift = max(abs(a - b) for a, b in zip(top_cols[:3], bottom_cols[:3], strict=True))
            m["vertical_drift_px"] = float(drift)
            if drift > 2.0:
                v.append(f"facade verticals still converge by {drift:.1f} px")
            # Horizontal edges stay horizontal: each column's dark run spans
            # the facade from the same roof line to the same base line.
            col_lum = rb.luminance(after)[:, max(0, top_cols[0] - 2) : top_cols[0] + 3].mean(axis=1)
            dark_rows = np.where(col_lum < 0.45)[0]
            m["column_row_span"] = (
                float(dark_rows.max() - dark_rows.min()) if dark_rows.size else 0.0
            )
            if m["column_row_span"] < 0.5 * h:
                v.append("rectified columns do not span the facade height")
    elif operation_id == "scene.foliage_wind_coherence":
        canopy = frame.foliage_mask > 0.5
        change = np.abs(after - before).sum(axis=2)
        outside = ~canopy
        m["outside_canopy_abs_change"] = float(change[outside].max())
        if m["outside_canopy_abs_change"] > 1.0 / 255.0:
            v.append("pixels outside the canopy moved")
        ys = np.mgrid[0 : after.shape[0], 0 : after.shape[1]][0].astype(np.float32)
        canopy_bottom = float(ys[canopy].max())
        s = np.clip(
            (canopy_bottom - ys) / max(float(ys[canopy].max() - ys[canopy].min()), 1.0), 0.0, 1.0
        )
        interior = rb.erode_mask(frame.foliage_mask, 2) > 0.5
        # Per-row mean absolute change: coherent motion grows monotonically with height.
        rows = np.unique(ys[interior].astype(int))
        row_change = np.array([change[r, interior[r]].mean() for r in rows])
        row_height = np.array([s[r, interior[r]].mean() for r in rows])
        m["height_displacement_correlation"] = rb.pearson(row_height, row_change)
        if m["height_displacement_correlation"] < 0.6:
            v.append("foliage motion is not coherent with height (no cantilever mode shape)")
        base_change = (
            float(row_change[row_height < 0.25].mean()) if np.any(row_height < 0.25) else 0.0
        )
        m["base_change"] = base_change
        if base_change > 0.02:
            v.append("canopy base moved (a rooted stem has zero displacement at the base)")
        mass_b = float(rb.luminance(before)[canopy].sum())
        mass_a = float(rb.luminance(after)[canopy].sum())
        m["canopy_mass_ratio"] = mass_a / max(mass_b, 1e-9)
        if not 0.9 <= m["canopy_mass_ratio"] <= 1.1:
            v.append("canopy luminance mass not conserved by the warp")
        # Independent cross-check: Lucas-Kanade optical flow between the two
        # frames must agree with the analytic modal displacement field.
        flow = cine.lucas_kanade_flow(before, after, window=7, iters=4, levels=3)
        ys_f, xs_f = np.mgrid[0 : after.shape[0], 0 : after.shape[1]].astype(np.float32)
        modal_dx = _foliage_displacement_field(frame)
        err = np.abs(flow[..., 0] - modal_dx)[interior]
        m["flow_modal_agreement_px"] = float(err.mean())
        if float(err.mean()) > 1.5:
            v.append("measured optical flow disagrees with the modal wind displacement")
    return m, v


def _foliage_displacement_field(frame: SceneFrame) -> np.ndarray:
    """The analytic per-pixel x displacement the foliage warp applies (for cross-checks)."""
    h, w = frame.shape
    gusts = wind.davenport_gusts(
        n_samples=8, dt=0.5, mean_speed=6.0, turbulence_intensity=0.35, seed=frame.seed
    )
    stem = wind.ModalStem(
        length=1.6, youngs_modulus=2.5e9, area_moment=2.0e-8, density=700.0, cross_area=8.0e-4
    )
    response = wind.modal_wind_response(stem, gusts, modes=3)
    tip = np.asarray(response.tip_displacement, dtype=np.float64)
    tip_now = float(tip[1]) if tip.ndim == 1 else float(tip[0, 1])
    ys, _xs = np.mgrid[0:h, 0:w].astype(np.float32)
    canopy = frame.foliage_mask > 0.5
    canopy_bottom = float(ys[canopy].max())
    canopy_height = float(ys[canopy].max() - ys[canopy].min())
    s = np.clip((canopy_bottom - ys) / max(canopy_height, 1.0), 0.0, 1.0)
    shape = stem.mode_shape(1, s.astype(np.float64)).astype(np.float32)
    sway: np.ndarray = (
        np.float32(0.08 * w) * np.float32(tip_now) * shape * frame.foliage_mask
    ).astype(np.float32)
    return sway


def execute_scene_operation(
    operation_id: str,
    frame: SceneFrame,
    *,
    signing_key: bytes | bytearray | None = None,
    job_id: str = "scene-runtime",
    project_id: str = "catalog-runtime-closure",
    clock_ns: Callable[[], int] | None = None,
    require_pass: bool = False,
) -> SceneOperationResult:
    """Execute one canonical scene operation on real pixels and verify its physics."""
    if operation_id not in _OPERATION_TABLE:
        raise ScenePipelineError(f"unknown scene operation {operation_id!r}")
    started = 0 if clock_ns is None else clock_ns()
    raw = np.asarray(_OPERATION_TABLE[operation_id](frame), dtype=np.float32)
    if not np.all(np.isfinite(raw)) or raw.min() < 0.0 or raw.max() > 1.0:
        raise SceneInvariantError(operation_id, ("output is not finite in [0, 1]",))
    png = rb.encode_png(rb.to_uint8(raw))
    output_sha = hashlib.sha256(png).hexdigest()
    input_sha = frame.png_sha256()
    metrics, violations = _physics_metrics(operation_id, frame, raw)
    passed = not violations
    if require_pass and not passed:
        raise SceneInvariantError(operation_id, tuple(violations))
    # A failed operation never receives a passport (see ``bind_artifact_passport``).
    passport: Mapping[str, Any] | None = None
    if signing_key is not None and passed:
        passport = bind_artifact_passport(
            operation_id=operation_id,
            png_bytes=png,
            input_sha256=input_sha,
            metrics=metrics,
            passed=passed,
            signing_key=signing_key,
            job_id=job_id,
            project_id=project_id,
        )
    return SceneOperationResult(
        operation_id=operation_id,
        output_sha256=output_sha,
        input_sha256=input_sha,
        png_bytes_size=len(png),
        metrics=MappingProxyType(dict(metrics)),
        violations=tuple(violations),
        passed=passed,
        elapsed_ns=0 if clock_ns is None else max(0, clock_ns() - started),
        png_bytes=png,
        passport=passport,
    )


def _native_catalog_operations() -> tuple[str, ...]:
    try:
        return tuple(sorted(catalog_registry().list_operations()))
    except Exception as exc:  # pragma: no cover - the pack registry is static
        raise ScenePipelineError(f"native scene registry is unavailable: {exc}") from exc


def run_scene_pipeline(
    frame: SceneFrame,
    *,
    operations: tuple[str, ...] = SCENE_OPERATION_IDS,
    signing_key: bytes | bytearray | None = None,
    clock_ns: Callable[[], int] | None = None,
) -> ScenePipelineReport:
    """Run every requested scene operation; fail closed on any physical violation."""
    for operation_id in operations:
        if operation_id not in _OPERATION_TABLE:
            raise ScenePipelineError(f"unknown scene operation {operation_id!r}")
    started = 0 if clock_ns is None else clock_ns()
    results = tuple(
        execute_scene_operation(
            operation_id,
            frame,
            signing_key=signing_key,
            clock_ns=clock_ns,
            require_pass=True,
        )
        for operation_id in operations
    )
    composite = hashlib.sha256(
        b"".join(bytes.fromhex(r.output_sha256) for r in results)
    ).hexdigest()
    return ScenePipelineReport(
        results=results,
        composite_sha256=composite,
        all_passed=True,
        total_elapsed_ns=0 if clock_ns is None else max(0, clock_ns() - started),
        native_catalog_operations=_native_catalog_operations(),
    )


def write_scene_result_png(result: SceneOperationResult, path: Path) -> Path:
    png = result.png_bytes
    if hashlib.sha256(png).hexdigest() != result.output_sha256:
        raise ScenePipelineError(
            f"{result.operation_id}: PNG bytes do not match the verified digest"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    return path
