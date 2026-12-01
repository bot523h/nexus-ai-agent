"""Real-byte runtime pipeline for the ten canonical ``portrait.*`` operations.

Forensic finding (Wave 7): ``creative/composition/portrait_ops.py``,
``portrait_imaging.py`` and the MORPHEUS skin/hair solvers were *unreachable*
from every production root, so no caller could execute — let alone verify —
the portrait catalogue. This executor closes that gap:

* it **directly imports** the portrait kernels (``portrait_imaging``), the
  radiative-relighting solver and the MORPHEUS spectral skin / Cosserat hair
  modules and wires them into ten deterministic operations;
* every operation runs on a real ``np.ndarray`` frame and produces a **real
  PNG byte stream** (``encode_png``) with a deterministic SHA-256;
* before/after **biometric identity** (block-luminance correlation), **skin
  chromophore absorbance conservation** (Beer–Lambert ``-ln(RGB)`` over the
  skin mask) and **pore-frequency energy preservation** (high-frequency
  residual energy, the guard against plastic over-blur) are measured and the
  operation **fails closed** when an invariant is broken;
* an :func:`bind_artifact_passport` step seals the output bytes to an
  ``ArtifactPassport`` (HMAC-SHA256) so the result is a provable artifact.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

import numpy as np

from nexus_ai_agent.creative.catalog_runtime_closure import _real_bytes as rb
from nexus_ai_agent.creative.composition import portrait_imaging as kernels
from nexus_ai_agent.creative.composition import portrait_ops
from nexus_ai_agent.creative.composition import radiative_relighting as relight
from nexus_ai_agent.creative.morpheus import cosserat_hair_marschner_brdf as hair
from nexus_ai_agent.creative.morpheus import spectral_skin_chromophore_sss as skin
from nexus_ai_agent.creative.studio.capabilities import CapabilityRegistry

__all__ = [
    "CatalogRuntimeError",
    "PORTRAIT_OPERATION_IDS",
    "PortraitFrame",
    "PortraitInvariantError",
    "PortraitOperationResult",
    "PortraitPipelineError",
    "PortraitPipelineReport",
    "bind_artifact_passport",
    "catalog_registry",
    "execute_portrait_operation",
    "run_portrait_pipeline",
    "synthetic_portrait_subject",
    "write_result_png",
]

PORTRAIT_OPERATION_IDS: Final[tuple[str, ...]] = (
    "portrait.skin_retouch_natural",
    "portrait.blemish_cleanup",
    "portrait.eye_clarity_enhance",
    "portrait.teeth_whiten_natural",
    "portrait.hair_flyaway_cleanup",
    "portrait.relight_three_point",
    "portrait.catchlight_sculpt",
    "portrait.depth_bokeh_portrait",
    "portrait.face_symmetry_subtle",
    "portrait.expression_micro_refine",
)

_IDENTITY_FLOOR: Final[float] = 0.985
# Re-lighting from a different key direction: the identity proxy is the
# retinex-normalised (illumination-invariant) block correlation, floor 0.80.
_IDENTITY_FLOOR_RELIGHT: Final[float] = 0.80
_IDENTITY_FLOOR_BOKEH: Final[float] = 0.93
_ABSORBANCE_TOLERANCE: Final[float] = 0.10
_PORE_RATIO_RANGE: Final[tuple[float, float]] = (0.5, 1.6)


class CatalogRuntimeError(RuntimeError):
    """Base class shared by the portrait and scene runtime failures."""


class PortraitPipelineError(CatalogRuntimeError):
    """Base class for portrait runtime failures."""


class PortraitInvariantError(PortraitPipelineError):
    """An operation produced output that violates a biometric invariant."""

    def __init__(self, operation_id: str, violations: tuple[str, ...]) -> None:
        super().__init__(f"{operation_id}: " + "; ".join(violations))
        self.operation_id = operation_id
        self.violations = violations


# --------------------------------------------------------------------------- #
# Frame + results
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PortraitFrame:
    """A deterministic portrait subject: image, biometric masks, depth and normals."""

    image: np.ndarray
    face_mask: np.ndarray
    skin_mask: np.ndarray
    eye_mask: np.ndarray
    teeth_mask: np.ndarray
    hair_mask: np.ndarray
    depth: np.ndarray
    normal_map: np.ndarray
    left_eye_center: tuple[float, float]
    right_eye_center: tuple[float, float]
    symmetry_axis_x: float
    seed: int = 0

    def __post_init__(self) -> None:
        img = rb.freeze_array(np.asarray(self.image, dtype=np.float32))
        h, w = img.shape[:2]
        if img.ndim != 3 or img.shape[2] != 3:
            raise PortraitPipelineError(f"portrait image must be (H, W, 3), got {img.shape}")
        for name in ("face_mask", "skin_mask", "eye_mask", "teeth_mask", "hair_mask"):
            mask = rb.freeze_array(np.asarray(getattr(self, name), dtype=np.float32))
            if mask.shape != (h, w):
                raise PortraitPipelineError(f"{name} must have shape {(h, w)}, got {mask.shape}")
            object.__setattr__(self, name, mask)
        depth = rb.freeze_array(np.asarray(self.depth, dtype=np.float32))
        normals = rb.freeze_array(np.asarray(self.normal_map, dtype=np.float32))
        if depth.shape != (h, w) or normals.shape != (h, w, 3):
            raise PortraitPipelineError("depth/normal map shape mismatch")
        object.__setattr__(self, "image", img)
        object.__setattr__(self, "depth", depth)
        object.__setattr__(self, "normal_map", normals)

    @property
    def shape(self) -> tuple[int, int]:
        return self.image.shape[:2]

    def png_bytes(self) -> bytes:
        return rb.encode_png(rb.to_uint8(self.image))

    def png_sha256(self) -> str:
        return hashlib.sha256(self.png_bytes()).hexdigest()


@dataclass(frozen=True)
class PortraitOperationResult:
    operation_id: str
    output_sha256: str
    input_sha256: str
    png_bytes_size: int
    identity_correlation: float
    skin_absorbance_delta: float
    pore_energy_ratio: float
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
            "identity_correlation": self.identity_correlation,
            "skin_absorbance_delta": self.skin_absorbance_delta,
            "pore_energy_ratio": self.pore_energy_ratio,
            "metrics": dict(self.metrics),
            "violations": list(self.violations),
            "passed": self.passed,
            "elapsed_ns": self.elapsed_ns,
            "passport_bound": self.passport is not None,
        }


@dataclass(frozen=True)
class PortraitPipelineReport:
    results: tuple[PortraitOperationResult, ...]
    composite_sha256: str
    all_passed: bool
    total_elapsed_ns: int
    #: The native ``portrait.refine`` operations of the pack registry this
    #: runtime closes onto (``composition.portrait_ops``), in registry order.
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
    """The native ``portrait.refine`` capability registry (``composition.portrait_ops``).

    The studio catalog operations executed here are the runtime closure *on top
    of* that registry: every kernel the executor calls is a NumPy kernel the
    registry's handlers dispatch to.
    """
    return portrait_ops.build_portrait_registry()


# --------------------------------------------------------------------------- #
# Deterministic synthetic subject
# --------------------------------------------------------------------------- #


def _line_pixels(
    p0: tuple[float, float], p1: tuple[float, float], steps: int
) -> tuple[np.ndarray, np.ndarray]:
    t = np.linspace(0.0, 1.0, steps)
    xs = p0[0] + (p1[0] - p0[0]) * t
    ys = p0[1] + (p1[1] - p0[1]) * t
    return np.round(ys).astype(int), np.round(xs).astype(int)


def synthetic_portrait_subject(size: int = 96, seed: int = 11) -> PortraitFrame:
    """Build a reproducible portrait: chromophore-derived skin, eyes, teeth, hair, blemish.

    The skin base colour is computed by the MORPHEUS spectral chromophore model
    at the canonical (650, 550, 450) nm wavelengths, so the frame's skin tone
    *is* a Melanin/Haemoglobin solution rather than an arbitrary RGB triple.
    """
    if size < 48 or size % 2:
        raise PortraitPipelineError("size must be an even integer >= 48")
    h = w = size
    rng = np.random.default_rng(seed)
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)

    profile = skin.evaluate_skin_chromophore_profile(
        skin.ChromophoreProperties(melanin_fraction=0.04, blood_fraction=0.025)
    )
    reflectance = np.asarray(profile.diffuse_reflectance_a, dtype=np.float32)
    skin_base = reflectance / max(float(reflectance.max()), 1e-6) * np.float32(0.86)

    face = rb.ellipse_mask(
        (h, w), center=(0.5 * w - 0.5, 0.53 * h - 0.5), radii=(0.30 * w, 0.37 * h)
    )
    # Sphere normals for the face: shading + relighting both derive from them.
    cx, cy = 0.5 * w - 0.5, 0.53 * h - 0.5
    rx, ry = 0.30 * w, 0.37 * h
    nx = (xs - cx) / rx
    ny = (ys - cy) / ry
    nz = np.sqrt(np.clip(1.0 - nx * nx - ny * ny, 0.0, 1.0))
    normals = np.stack([nx, ny, nz], axis=-1).astype(np.float32)
    norm = np.linalg.norm(normals, axis=-1, keepdims=True)
    # ``np.linalg.norm`` is typed (and computed) in float64, so the normalised
    # map is a *new* float64 array rather than a re-typed ``normals``; the
    # synthetic subject's bytes are pinned, so nothing is cast here.
    unit_normals = normals / np.maximum(norm, 1e-6)
    unit_normals[face <= 0.5] = np.array([0.0, 0.0, 1.0], dtype=np.float32)

    key_light = np.array([-0.55, -0.45, 0.70], dtype=np.float32)
    key_light /= np.linalg.norm(key_light)
    lambert = np.clip(unit_normals @ key_light, 0.0, None)
    shading = (0.58 + 0.42 * lambert).astype(np.float32)
    # Nose shadow: soft darkening along the vertical centre line below the eyes.
    nose = np.exp(-((xs - cx) ** 2) / (2 * (0.025 * w) ** 2)) * np.clip(
        (ys - 0.52 * h) / (0.3 * h), 0, 1
    )
    shading *= 1.0 - 0.12 * nose

    img: np.ndarray = np.zeros((h, w, 3), dtype=np.float32)
    bg_t = (ys / max(h - 1, 1))[..., None]
    img[:] = np.array([0.58, 0.64, 0.72], dtype=np.float32) * (1.0 - 0.35 * bg_t) + np.array(
        [0.20, 0.24, 0.30], dtype=np.float32
    ) * (0.35 * bg_t)
    img += (rng.standard_normal((h, w, 1)) * 0.012).astype(np.float32)

    skin_pixels = skin_base[None, None, :] * shading[..., None]
    pores = (rng.standard_normal((h, w, 1)) * 0.018).astype(np.float32)
    skin_pixels = np.clip(skin_pixels + pores, 0.0, 1.0)
    img = np.where(face[..., None] > 0.5, skin_pixels, img)

    # Blemish: a compact dark spot on the cheek.
    blemish = ((xs - 0.63 * w) ** 2 + (ys - 0.60 * h) ** 2) <= (0.018 * w) ** 2
    img[blemish] *= 0.62

    # Eyes: sclera, iris, pupil (left/right mirrored about the symmetry axis).
    left_eye = (0.40 * w - 0.5, 0.47 * h - 0.5)
    right_eye = (0.60 * w - 0.5, 0.47 * h - 0.5)
    eye_mask = np.zeros((h, w), dtype=np.float32)
    for ex, ey in (left_eye, right_eye):
        sclera = ((xs - ex) / (0.055 * w)) ** 2 + ((ys - ey) / (0.028 * h)) ** 2 <= 1.0
        iris = (xs - ex) ** 2 + (ys - ey) ** 2 <= (0.018 * w) ** 2
        pupil = (xs - ex) ** 2 + (ys - ey) ** 2 <= (0.0075 * w) ** 2
        img[sclera] = np.array([0.90, 0.87, 0.84], dtype=np.float32)
        img[iris] = np.array([0.22, 0.33, 0.48], dtype=np.float32)
        img[pupil] = np.array([0.03, 0.03, 0.04], dtype=np.float32)
        eye_mask[sclera] = 1.0

    # Mouth + teeth.
    mouth = ((xs - cx) / (0.085 * w)) ** 2 + ((ys - 0.665 * h) / (0.014 * h)) ** 2 <= 1.0
    img[mouth] = np.array([0.42, 0.18, 0.18], dtype=np.float32)
    teeth_mask = rb.rect_mask(
        (h, w),
        origin=(int(0.455 * w), int(0.6605 * h)),
        size=(max(2, int(0.09 * w)), max(2, int(0.008 * h))),
    )
    img[teeth_mask > 0.5] = np.array([0.80, 0.77, 0.68], dtype=np.float32)

    # Hair: cap above the face plus a strand texture; a few flyaways stick out.
    cap = rb.ellipse_mask(
        (h, w), center=(0.5 * w - 0.5, 0.30 * h - 0.5), radii=(0.335 * w, 0.215 * h)
    )
    hair_mask = ((cap > 0.5) & (face <= 0.5)).astype(np.float32)
    strands = 0.5 + 0.5 * np.sin(xs / max(w, 1) * 2 * np.pi * 38.0)
    hair_px = np.array([0.13, 0.09, 0.06], dtype=np.float32)[None, None, :] * (
        0.7 + 0.5 * strands[..., None]
    )
    img = np.where(hair_mask[..., None] > 0.5, np.clip(hair_px, 0, 1), img)
    flyaway_lines = (
        ((0.22 * w, 0.25 * h), (0.06 * w, 0.08 * h)),
        ((0.78 * w, 0.25 * h), (0.94 * w, 0.08 * h)),
        ((0.23 * w, 0.37 * h), (0.07 * w, 0.50 * h)),
        ((0.77 * w, 0.37 * h), (0.93 * w, 0.50 * h)),
    )
    flyaway_pixels = np.zeros((h, w), dtype=bool)
    for p0, p1 in flyaway_lines:
        ly, lx = _line_pixels(p0, p1, 64)
        valid = (ly >= 0) & (ly < h) & (lx >= 0) & (lx < w)
        flyaway_pixels[ly[valid], lx[valid]] = True
        flyaway_pixels[np.clip(ly + 1, 0, h - 1)[valid], lx[valid]] = True
    flyaway_pixels &= hair_mask <= 0.5
    flyaway_pixels &= face <= 0.5
    img[flyaway_pixels] = np.array([0.07, 0.05, 0.04], dtype=np.float32)

    skin_mask = ((face > 0.5) & (eye_mask <= 0.5) & (mouth <= 0.5) & (hair_mask <= 0.5)).astype(
        np.float32
    )
    # Subject sits on the focal plane (a flat, near-constant depth) while the
    # background is far away; only a 1 % depth ripple remains on the face.
    depth: np.ndarray = np.ones((h, w), dtype=np.float32)
    depth[face > 0.5] = 0.35 + 0.01 * (1.0 - nz[face > 0.5])
    depth[hair_mask > 0.5] = 0.34
    depth = np.clip(depth, 0.0, 1.0).astype(np.float32)
    img = np.clip(img, 0.0, 1.0).astype(np.float32)
    return PortraitFrame(
        image=img,
        face_mask=face,
        skin_mask=skin_mask,
        eye_mask=eye_mask,
        teeth_mask=teeth_mask,
        hair_mask=hair_mask,
        depth=depth,
        normal_map=unit_normals,
        left_eye_center=left_eye,
        right_eye_center=right_eye,
        symmetry_axis_x=0.5 * w - 0.5,
        seed=seed,
    )


# --------------------------------------------------------------------------- #
# The ten operations (pure: float32 HxWx3 in -> float32 HxWx3 out)
# --------------------------------------------------------------------------- #


def _blend(base: np.ndarray, patch: np.ndarray, mask: np.ndarray) -> np.ndarray:
    m = (np.asarray(mask, dtype=np.float32) > 0.5)[..., None]
    return np.where(m, patch, base).astype(np.float32)


def _op_skin_retouch_natural(frame: PortraitFrame) -> np.ndarray:
    """Frequency separation: even out tone (low band) while keeping >= 60 % of pores."""
    img = frame.image
    low = kernels.gaussian_blur(img, 2.5)
    high = img - low
    retouched = np.clip(low + np.float32(0.78) * high, 0.0, 1.0)
    # Chromophore conservation: re-anchor the retouched skin's mean absorbance.
    target = rb.skin_absorbance(img, frame.skin_mask)
    current = rb.skin_absorbance(np.clip(retouched, 1e-3, 1.0), frame.skin_mask)
    gain = np.exp(np.array(target, dtype=np.float32) - np.array(current, dtype=np.float32))
    retouched = np.clip(retouched * gain[None, None, :], 0.0, 1.0)
    return _blend(img, retouched, frame.skin_mask)


def _op_blemish_cleanup(frame: PortraitFrame) -> np.ndarray:
    """Detect compact dark outliers in skin and heal them from the local low band."""
    img = frame.image
    local = kernels.gaussian_blur(img, 4.0)
    diff = rb.luminance(img) - rb.luminance(local)
    candidates = (frame.skin_mask > 0.5) & (diff < -0.05)
    healed = kernels.gaussian_blur(img, 3.0)
    mask = rb.dilate_mask(candidates.astype(np.float32), 1) * frame.skin_mask
    return _blend(img, healed, mask)


def _op_eye_clarity_enhance(frame: PortraitFrame) -> np.ndarray:
    """Unsharp mask confined to the eyes (local contrast, no global sharpening)."""
    img = frame.image
    sharp = np.clip(img + np.float32(0.9) * (img - kernels.gaussian_blur(img, 1.2)), 0.0, 1.0)
    return _blend(img, sharp, frame.eye_mask)


def _op_teeth_whiten_natural(frame: PortraitFrame) -> np.ndarray:
    return kernels.teeth_whitening(frame.image, frame.teeth_mask, strength=0.45)


def _op_hair_flyaway_cleanup(frame: PortraitFrame) -> np.ndarray:
    """Remove thin strands outside the hair mass; strand flow from the Cosserat solve."""
    img = frame.image
    h, w = img.shape[:2]
    # A strand rooted at the top of the head, relaxed under gravity, gives the
    # coherent flow direction the real hair follows.
    root = np.array(
        [[0.5 * w, 0.12 * h, 0.0], [0.5 * w, 0.20 * h, 0.0], [0.5 * w, 0.29 * h, 0.0]],
        dtype=np.float64,
    )
    strand = hair.build_cosserat_hair_strand(root, strand_id=0)
    relaxed = hair.solve_cosserat_strand_pbd(
        strand, scalp_anchor=root[0], dt=0.016, gravity=np.array([0.0, 9.81, 0.0])
    )
    flow = np.asarray(relaxed.tangents, dtype=np.float32).mean(axis=0)
    flow_angle = math.atan2(float(flow[1]), float(flow[0]))  # image-space (y down)

    ring = (
        (rb.dilate_mask(frame.hair_mask, 12) > 0.5)
        & (frame.hair_mask <= 0.5)
        & (frame.face_mask <= 0.5)
    )
    # Background estimate that *excludes* hair and face pixels, so a strand is
    # compared with the sky/wall behind it rather than with the hair mass next
    # to it.
    keep = (~((frame.hair_mask > 0.5) | (frame.face_mask > 0.5))).astype(np.float32)
    denom = kernels.gaussian_blur(keep, 4.0)
    numer = kernels.gaussian_blur(img * keep[..., None], 4.0)
    background = numer / np.maximum(denom[..., None], 1e-3)
    gray = rb.luminance(img)
    thin_dark = (gray < rb.luminance(background) - 0.08) & ring
    # Structure orientation via image gradients; the coherent strand flow (from
    # the Cosserat solve) runs down the head, so anything sticking out at more
    # than 30 degrees from it is a flyaway.
    gy, gx = np.gradient(kernels.gaussian_blur(gray[..., None], 1.0)[..., 0])
    edge_angle = np.arctan2(gy, gx) + np.float32(np.pi / 2)
    deviation = np.abs(
        np.mod(edge_angle - np.float32(flow_angle) + np.float32(np.pi / 2), np.float32(np.pi))
        - np.float32(np.pi / 2)
    )
    flow_aligned = deviation <= np.float32(np.pi / 6)
    flyaways = thin_dark & ~flow_aligned
    cleaned = np.where(flyaways[..., None], np.clip(background, 0.0, 1.0), img)
    return _blend(img, cleaned, flyaways.astype(np.float32))


def _unit3(v: tuple[float, float, float]) -> tuple[float, float, float]:
    """Normalise a 3-vector given as a plain tuple (typed for kernel callers)."""
    n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    return (v[0] / n, v[1] / n, v[2] / n)


_KEY_DIRECTION: Final[tuple[float, float, float]] = _unit3((0.55, -0.45, 0.70))


def _three_point_lights() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    key = np.array([0.55, -0.45, 0.70], dtype=np.float32)
    fill = np.array([-0.75, -0.10, 0.65], dtype=np.float32)
    rim = np.array([-0.15, 0.80, 0.35], dtype=np.float32)
    return tuple(v / np.linalg.norm(v) for v in (key, fill, rim))  # type: ignore[return-value]


def _three_point_probe(
    *, angular_sigma: float = 0.35, ambient: float = 0.12
) -> relight.SphericalHarmonicsLightProbe:
    """Order-2 SH probe of a key/fill/rim three-point rig of soft area lights.

    The rig is rendered as a small equirectangular environment frame (three
    Gaussian lobes around the light directions plus an ambient floor) and
    projected onto the SH basis with ``estimate_sh_from_environment_frame``.
    Soft lights keep the order-2 irradiance strictly positive on the face
    normals; Dirac lights would ring negative and punch black holes.
    """
    key, fill, rim = _three_point_lights()
    lobes = (
        (key, np.array([1.00, 0.96, 0.90], dtype=np.float64), 1.0),
        (fill, np.array([0.30, 0.33, 0.38], dtype=np.float64), 0.45),
        (rim, np.array([0.28, 0.30, 0.34], dtype=np.float64), 0.40),
    )
    height, width = 48, 96
    dirs = relight._directions_equirectangular(height, width)  # noqa: SLF001 - same-package helper
    frame = np.full((height, width, 3), ambient, dtype=np.float64)
    for direction, intensity, sigma in lobes:
        angle = np.arccos(np.clip(dirs @ direction, -1.0, 1.0))
        frame += (
            intensity[None, None, :]
            * np.exp(-(angle * angle) / (2.0 * (angular_sigma * sigma) ** 2))[..., None]
        )
    return relight.estimate_sh_from_environment_frame(frame)


def _op_relight_three_point(frame: PortraitFrame) -> np.ndarray:
    """SH light-probe transfer: observed lighting -> key/fill/rim three-point rig.

    The source probe is *fitted from the subject's own normals and shading*
    (``estimate_sh_from_subject_normals``), the target probe is the analytic
    three-point rig, and the energy-conserving irradiance ratio of
    ``relight_subject_to_environment`` is applied to the intrinsic albedo.
    """
    img = frame.image
    mask = (frame.skin_mask > 0.5).astype(np.float32)
    # Fit the *lighting*, not the albedo: the SH fit runs on the achromatic
    # shading (luminance replicated per channel) so the source probe is
    # colour-neutral and the irradiance ratio cannot re-pigment the skin.
    shading_grey = np.repeat(rb.luminance(img)[..., None], 3, axis=2).astype(np.float32)
    source = relight.estimate_sh_from_subject_normals(
        shading_grey, frame.normal_map, mask, ridge_lambda=1e-2
    )
    target = _three_point_probe()
    # Exposure-match the rig to the observed lighting: only the *direction* of
    # light changes, never the overall exposure (that is a different operation).
    inside = mask > 0.5
    src_mean = float(source.irradiance(frame.normal_map)[inside].mean())
    tgt_mean = float(target.irradiance(frame.normal_map)[inside].mean())
    target = target.scaled(src_mean / max(tgt_mean, 1e-9))
    lit = relight.relight_subject_to_environment(
        img,
        frame.normal_map,
        mask,
        source_probe=source,
        target_probe=target,
        roughness=0.45,
        specular_strength=0.0,
    )
    # Bounded Cook-Torrance key specular (the raw term diverges at grazing
    # angles where n.v -> 0, which would re-pigment the skin edges).
    key, _, _ = _three_point_lights()
    spec = relight.cook_torrance_specular(
        frame.normal_map,
        (0.0, 0.0, 1.0),
        _KEY_DIRECTION,
        roughness=0.5,
        f0=(0.03, 0.03, 0.03),
    )
    lit = lit + np.clip(spec, 0.0, 0.25) * np.float32(0.5) * mask[..., None]
    # Exposure-normalise on the skin so chromophore absorbance is conserved.
    target_abs = rb.skin_absorbance(img, frame.skin_mask)
    current = rb.skin_absorbance(np.clip(lit, 1e-3, 1.0), frame.skin_mask)
    gain = np.exp(np.array(target_abs, dtype=np.float32) - np.array(current, dtype=np.float32))
    lit = np.clip(lit * gain[None, None, :], 0.0, 1.0)
    return _blend(img, lit, frame.skin_mask)


def _op_catchlight_sculpt(frame: PortraitFrame) -> np.ndarray:
    """Specular catchlights on both eyeballs from the key light (mirrored placement)."""
    img = frame.image
    h, w = img.shape[:2]
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    key, _, _ = _three_point_lights()
    catch = np.zeros_like(img)
    for ex, ey in (frame.left_eye_center, frame.right_eye_center):
        r = 0.055 * w
        dx = (xs - ex) / r
        dy = (ys - ey) / r
        inside = (dx * dx + dy * dy) <= 1.0
        nx = np.where(inside, dx, 0.0).astype(np.float32)
        ny = np.where(inside, dy, 0.0).astype(np.float32)
        nz = np.sqrt(np.clip(1.0 - nx * nx - ny * ny, 0.0, 1.0))
        eye_normals = np.stack([nx, ny, nz], axis=-1).astype(np.float32)
        eye_normals /= np.maximum(np.linalg.norm(eye_normals, axis=-1, keepdims=True), 1e-6)
        spec = relight.cook_torrance_specular(
            eye_normals,
            (0.0, 0.0, 1.0),
            _KEY_DIRECTION,
            roughness=0.22,
            f0=(0.06, 0.06, 0.06),
        )
        catch += np.clip(spec * np.float32(1.6), 0.0, 1.0) * inside[..., None]
    out = np.clip(img + catch, 0.0, 1.0)
    return _blend(img, out, frame.eye_mask)


def _op_depth_bokeh_portrait(frame: PortraitFrame) -> np.ndarray:
    focus = float(np.median(frame.depth[frame.face_mask > 0.5]))
    return kernels.depth_of_field_bokeh(frame.image, frame.depth, focus=focus, blades=7)


def _op_face_symmetry_subtle(frame: PortraitFrame) -> np.ndarray:
    """Blend toward the mirror image about the estimated symmetry axis (25 %)."""
    img = frame.image
    h, w = img.shape[:2]
    axis = frame.symmetry_axis_x
    src_x = np.clip(2.0 * axis - np.arange(w, dtype=np.float32), 0, w - 1)
    mirrored = img[:, src_x.astype(np.int32)]
    blended = np.clip(img * np.float32(0.75) + mirrored * np.float32(0.25), 0.0, 1.0)
    return _blend(img, blended, frame.face_mask)


def _op_expression_micro_refine(frame: PortraitFrame) -> np.ndarray:
    """Thin-plate-spline micro morph: lift the mouth corners by ~1 px symmetrically."""
    img = frame.image
    h, w = img.shape[:2]
    cx = frame.symmetry_axis_x
    mouth_y = 0.665 * h - 0.5
    anchors = tuple(
        (
            float(cx + 0.29 * w * math.cos(a)),
            float(0.53 * h - 0.5 + 0.36 * h * math.sin(a)),
            float(cx + 0.29 * w * math.cos(a)),
            float(0.53 * h - 0.5 + 0.36 * h * math.sin(a)),
        )
        for a in np.linspace(0.0, 2.0 * math.pi, 10, endpoint=False)
    )
    control_points = (
        (float(cx - 0.085 * w), float(mouth_y), float(cx - 0.085 * w), float(mouth_y - 1.2)),
        (float(cx + 0.085 * w), float(mouth_y), float(cx + 0.085 * w), float(mouth_y - 1.2)),
        (float(cx), float(0.86 * h), float(cx), float(0.86 * h)),
    ) + anchors
    warped = kernels.micro_expression_morph(img, control_points)
    return _blend(img, warped, frame.face_mask)


_OPERATION_TABLE: Final[Mapping[str, Callable[[PortraitFrame], np.ndarray]]] = MappingProxyType(
    {
        "portrait.skin_retouch_natural": _op_skin_retouch_natural,
        "portrait.blemish_cleanup": _op_blemish_cleanup,
        "portrait.eye_clarity_enhance": _op_eye_clarity_enhance,
        "portrait.teeth_whiten_natural": _op_teeth_whiten_natural,
        "portrait.hair_flyaway_cleanup": _op_hair_flyaway_cleanup,
        "portrait.relight_three_point": _op_relight_three_point,
        "portrait.catchlight_sculpt": _op_catchlight_sculpt,
        "portrait.depth_bokeh_portrait": _op_depth_bokeh_portrait,
        "portrait.face_symmetry_subtle": _op_face_symmetry_subtle,
        "portrait.expression_micro_refine": _op_expression_micro_refine,
    }
)

# Which operations are allowed to touch skin chromophores at all.
_SKIN_TOUCHING: Final[frozenset[str]] = frozenset(
    {
        "portrait.skin_retouch_natural",
        "portrait.blemish_cleanup",
        "portrait.hair_flyaway_cleanup",
        "portrait.relight_three_point",
        "portrait.depth_bokeh_portrait",
        "portrait.face_symmetry_subtle",
        "portrait.expression_micro_refine",
    }
)
_PORE_GUARDED: Final[frozenset[str]] = frozenset(
    {
        "portrait.skin_retouch_natural",
        "portrait.blemish_cleanup",
        "portrait.face_symmetry_subtle",
        "portrait.expression_micro_refine",
    }
)
_IDENTITY_FLOORS: Final[Mapping[str, float]] = MappingProxyType(
    {
        "portrait.relight_three_point": _IDENTITY_FLOOR_RELIGHT,
        "portrait.depth_bokeh_portrait": _IDENTITY_FLOOR_BOKEH,
    }
)


# --------------------------------------------------------------------------- #
# Verification + execution
# --------------------------------------------------------------------------- #


def _verify(
    operation_id: str, frame: PortraitFrame, output: np.ndarray
) -> tuple[dict[str, float], list[str]]:
    metrics: dict[str, float] = {}
    violations: list[str] = []
    # Compare like with like: the deliverable is 8-bit, so the reference is
    # the quantised input frame (otherwise every op would show quantisation noise).
    before = rb.to_float01(rb.to_uint8(frame.image))
    after = rb.to_float01(rb.to_uint8(np.asarray(output, dtype=np.float32)))
    if after.shape != before.shape:
        raise PortraitInvariantError(
            operation_id, (f"output shape {after.shape} != input {before.shape}",)
        )
    raw = np.asarray(output, dtype=np.float32)
    if not np.all(np.isfinite(raw)) or raw.min() < 0.0 or raw.max() > 1.0:
        raise PortraitInvariantError(operation_id, ("output is not finite in [0, 1]",))

    identity = rb.identity_correlation(before, after)
    metrics["identity_correlation"] = identity
    if operation_id == "portrait.relight_three_point":
        # A re-light legitimately reorganises large-scale luminance; identity is
        # judged on the illumination-normalised reflectance structure instead.
        identity = rb.illumination_invariant_identity(before, after)
        metrics["illumination_invariant_identity"] = identity
    floor = _IDENTITY_FLOORS.get(operation_id, _IDENTITY_FLOOR)
    if identity < floor:
        violations.append(f"identity_correlation {identity:.4f} < {floor}")

    absorb_before = rb.skin_absorbance(before, frame.skin_mask)
    absorb_after = rb.skin_absorbance(np.clip(after, 1e-4, 1.0), frame.skin_mask)
    delta = max(abs(a - b) for a, b in zip(absorb_before, absorb_after, strict=True))
    metrics["skin_absorbance_delta"] = delta
    if operation_id in _SKIN_TOUCHING:
        if delta > _ABSORBANCE_TOLERANCE:
            violations.append(f"skin absorbance moved {delta:.4f} > {_ABSORBANCE_TOLERANCE}")
    elif delta > 1e-5:
        violations.append(f"skin chromophores changed by {delta:.6f} in a non-skin operation")

    pore_mask = rb.erode_mask(frame.skin_mask, 4)
    if float(pore_mask.sum()) < 16:
        pore_mask = frame.skin_mask
    pores_before = rb.high_frequency_energy(before, pore_mask)
    pores_after = rb.high_frequency_energy(after, pore_mask)
    ratio = pores_after / max(pores_before, 1e-9)
    metrics["pore_energy_ratio"] = ratio
    if operation_id in _PORE_GUARDED and not (
        _PORE_RATIO_RANGE[0] <= ratio <= _PORE_RATIO_RANGE[1]
    ):
        violations.append(f"pore energy ratio {ratio:.3f} outside {_PORE_RATIO_RANGE}")
    if operation_id == "portrait.relight_three_point" and not (0.3 <= ratio <= 3.0):
        # Re-lighting scales micro-contrast with the local irradiance; it must
        # never smooth it away (plastic skin) or amplify it without bound.
        violations.append(f"pore energy ratio {ratio:.3f} outside the re-lighting band (0.3, 3.0)")
    if operation_id not in _SKIN_TOUCHING and abs(ratio - 1.0) > 0.02:
        violations.append(f"skin micro-texture changed (ratio {ratio:.3f}) in a non-skin operation")
    return metrics, violations


def _extra_metric(operation_id: str, frame: PortraitFrame, output: np.ndarray) -> dict[str, float]:
    """Operation-specific physical metric (reported, and checked where noted)."""
    before = frame.image
    after = np.asarray(output, dtype=np.float32)
    extra: dict[str, float] = {}
    before = rb.to_float01(rb.to_uint8(before))
    after = rb.to_float01(rb.to_uint8(after))
    if operation_id == "portrait.blemish_cleanup":
        local_b = rb.luminance(kernels.gaussian_blur(before, 4.0))
        spots_b = (frame.skin_mask > 0.5) & (rb.luminance(before) - local_b < -0.05)
        local_a = rb.luminance(kernels.gaussian_blur(after, 4.0))
        spots_a = (frame.skin_mask > 0.5) & (rb.luminance(after) - local_a < -0.05)
        extra["blemish_pixels_before"] = float(spots_b.sum())
        extra["blemish_pixels_after"] = float(spots_a.sum())
    elif operation_id == "portrait.eye_clarity_enhance":
        extra["eye_hf_energy_ratio"] = rb.high_frequency_energy(after, frame.eye_mask) / max(
            rb.high_frequency_energy(before, frame.eye_mask), 1e-9
        )
    elif operation_id == "portrait.teeth_whiten_natural":
        extra["teeth_luminance_before"] = rb.relative_luminance_mean(before, frame.teeth_mask)
        extra["teeth_luminance_after"] = rb.relative_luminance_mean(after, frame.teeth_mask)
    elif operation_id == "portrait.hair_flyaway_cleanup":
        ring = (
            (rb.dilate_mask(frame.hair_mask, 12) > 0.5)
            & (frame.hair_mask <= 0.5)
            & (frame.face_mask <= 0.5)
        )
        dark_b = ring & (rb.luminance(before) < 0.35)
        dark_a = ring & (rb.luminance(after) < 0.35)
        extra["flyaway_pixels_before"] = float(dark_b.sum())
        extra["flyaway_pixels_after"] = float(dark_a.sum())
    elif operation_id == "portrait.relight_three_point":
        key, _, _ = _three_point_lights()
        lam = np.clip(frame.normal_map @ key, 0.0, None)
        delta_lum = rb.luminance(after) - rb.luminance(before)
        m = frame.face_mask > 0.5
        extra["shading_light_correlation"] = rb.pearson(lam[m], delta_lum[m])
    elif operation_id == "portrait.catchlight_sculpt":
        added = np.clip(rb.luminance(after) - rb.luminance(before), 0.0, None)
        h, w = added.shape
        ys, xs = np.mgrid[0:h, 0:w]
        centroids: list[tuple[float, float]] = []
        for ex, ey in (frame.left_eye_center, frame.right_eye_center):
            win = ((xs - ex) ** 2 + (ys - ey) ** 2) <= (0.06 * w) ** 2
            weight = added * win
            total = float(weight.sum())
            if total <= 0:
                centroids.append((float("nan"), float("nan")))
                continue
            centroids.append(
                (float((xs * weight).sum() / total), float((ys * weight).sum() / total))
            )
        (lx, ly), (rx, ry) = centroids
        # One light source => the catchlight sits at the *same* relative offset
        # in both eyes: the reflection of the key light about the eye normal.
        key, _, _ = _three_point_lights()
        half = key + np.array([0.0, 0.0, 1.0], dtype=np.float32)
        half /= float(np.linalg.norm(half))
        r_eye = 0.055 * w
        expected_dx = float(half[0]) * r_eye
        extra["catchlight_left_dx"] = lx - frame.left_eye_center[0]
        extra["catchlight_right_dx"] = rx - frame.right_eye_center[0]
        extra["catchlight_dx_consistency_error"] = abs(
            (lx - frame.left_eye_center[0]) - (rx - frame.right_eye_center[0])
        )
        extra["catchlight_dy_mismatch"] = abs(ly - ry)
        extra["catchlight_expected_dx"] = expected_dx
        extra["catchlight_dx_physics_error"] = abs(
            0.5 * (extra["catchlight_left_dx"] + extra["catchlight_right_dx"]) - expected_dx
        )
        extra["catchlight_energy"] = float(added.sum())
    elif operation_id == "portrait.depth_bokeh_portrait":
        bg = frame.depth > 0.8
        extra["background_hf_energy_ratio"] = rb.high_frequency_energy(after, bg) / max(
            rb.high_frequency_energy(before, bg), 1e-9
        )
        extra["subject_hf_energy_ratio"] = rb.high_frequency_energy(after, frame.face_mask) / max(
            rb.high_frequency_energy(before, frame.face_mask), 1e-9
        )
    elif operation_id == "portrait.face_symmetry_subtle":

        def asymmetry(img: np.ndarray) -> float:
            mirrored = img[
                :,
                np.clip(
                    2.0 * frame.symmetry_axis_x - np.arange(img.shape[1], dtype=np.float32),
                    0,
                    img.shape[1] - 1,
                ).astype(np.int32),
            ]
            return float(
                np.abs(rb.luminance(img) - rb.luminance(mirrored))[frame.face_mask > 0.5].mean()
            )

        extra["symmetry_error_before"] = asymmetry(before)
        extra["symmetry_error_after"] = asymmetry(after)
    elif operation_id == "portrait.expression_micro_refine":
        change = np.abs(rb.luminance(after) - rb.luminance(before))
        h, w = change.shape
        ys, xs = np.mgrid[0:h, 0:w]
        mouth = ((xs - frame.symmetry_axis_x) ** 2 + (ys - 0.665 * h) ** 2) <= (0.15 * w) ** 2
        extra["mouth_region_change"] = float(change[mouth].mean())
        extra["far_region_change"] = float(change[~mouth].mean())
    return extra


def _extra_violations(operation_id: str, extra: Mapping[str, float]) -> list[str]:
    out: list[str] = []
    if (
        operation_id == "portrait.blemish_cleanup"
        and extra["blemish_pixels_after"] > 0.25 * extra["blemish_pixels_before"]
    ):
        out.append("blemish pixels not reduced by >= 75 %")
    if operation_id == "portrait.eye_clarity_enhance" and extra["eye_hf_energy_ratio"] < 1.25:
        out.append("eye local contrast did not increase")
    if (
        operation_id == "portrait.teeth_whiten_natural"
        and extra["teeth_luminance_after"] <= extra["teeth_luminance_before"]
    ):
        out.append("teeth did not brighten")
    if (
        operation_id == "portrait.hair_flyaway_cleanup"
        and extra["flyaway_pixels_after"] > 0.35 * extra["flyaway_pixels_before"]
    ):
        out.append("flyaway strands not reduced by >= 65 %")
    if operation_id == "portrait.relight_three_point" and extra["shading_light_correlation"] < 0.35:
        out.append("re-lighting does not follow the key light (n.L correlation too low)")
    if operation_id == "portrait.catchlight_sculpt":
        if extra["catchlight_energy"] < 0.25:
            out.append("no visible catchlight energy was added")
        if extra["catchlight_dx_consistency_error"] > 1.5 or extra["catchlight_dy_mismatch"] > 1.5:
            out.append("catchlights are not placed consistently in both eyes")
        if extra["catchlight_dx_physics_error"] > 2.0:
            out.append("catchlight offset disagrees with the key-light reflection direction")
    if operation_id == "portrait.depth_bokeh_portrait":
        if extra["background_hf_energy_ratio"] > 0.7:
            out.append("background was not defocused")
        if extra["subject_hf_energy_ratio"] < 0.85:
            out.append("in-focus subject lost detail")
    if (
        operation_id == "portrait.face_symmetry_subtle"
        and extra["symmetry_error_after"] >= extra["symmetry_error_before"]
    ):
        out.append("symmetry error did not decrease")
    if operation_id == "portrait.expression_micro_refine":
        if extra["mouth_region_change"] <= extra["far_region_change"] * 3.0:
            out.append("micro-expression change is not localised to the mouth")
    return out


def execute_portrait_operation(
    operation_id: str,
    frame: PortraitFrame,
    *,
    signing_key: bytes | bytearray | None = None,
    job_id: str = "portrait-runtime",
    project_id: str = "catalog-runtime-closure",
    clock_ns: Callable[[], int] | None = None,
    require_pass: bool = False,
) -> PortraitOperationResult:
    """Execute one canonical portrait operation on real pixels and verify it."""
    if operation_id not in _OPERATION_TABLE:
        raise PortraitPipelineError(f"unknown portrait operation {operation_id!r}")
    started = 0 if clock_ns is None else clock_ns()
    output = np.asarray(_OPERATION_TABLE[operation_id](frame), dtype=np.float32)
    # The raw kernel output is validated *before* quantisation so that an
    # out-of-range or non-finite result is refused rather than silently clipped.
    if not np.all(np.isfinite(output)) or output.min() < 0.0 or output.max() > 1.0:
        raise PortraitInvariantError(operation_id, ("output is not finite in [0, 1]",))
    output_u8 = rb.to_uint8(output)
    png = rb.encode_png(output_u8)
    output_sha = hashlib.sha256(png).hexdigest()
    input_sha = frame.png_sha256()
    metrics, violations = _verify(operation_id, frame, rb.to_float01(output_u8))
    extra = _extra_metric(operation_id, frame, output)
    metrics.update(extra)
    violations.extend(_extra_violations(operation_id, extra))
    passed = not violations
    if require_pass and not passed:
        raise PortraitInvariantError(operation_id, tuple(violations))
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
    elapsed = 0 if clock_ns is None else max(0, clock_ns() - started)
    return PortraitOperationResult(
        operation_id=operation_id,
        output_sha256=output_sha,
        input_sha256=input_sha,
        png_bytes_size=len(png),
        identity_correlation=metrics["identity_correlation"],
        skin_absorbance_delta=metrics["skin_absorbance_delta"],
        pore_energy_ratio=metrics["pore_energy_ratio"],
        metrics=MappingProxyType(dict(metrics)),
        violations=tuple(violations),
        passed=passed,
        elapsed_ns=elapsed,
        png_bytes=png,
        passport=passport,
    )


def bind_artifact_passport(
    *,
    operation_id: str,
    png_bytes: bytes,
    input_sha256: str,
    metrics: Mapping[str, float],
    passed: bool,
    signing_key: bytes | bytearray,
    job_id: str,
    project_id: str,
) -> Mapping[str, Any]:
    """Seal the PNG bytes + verification metrics into a version-2 ArtifactPassport.

    Only a verified (``passed=True``) artifact is ever sealed: the passport's
    ``verifier_status`` is its claim that the invariants held, so a FAIL result
    is refused here with a typed error instead of a bare ``PassportError``.
    """
    if not isinstance(signing_key, (bytes, bytearray)) or len(signing_key) < 32:
        raise CatalogRuntimeError("passport signing key must be at least 32 bytes")
    if not passed:
        raise CatalogRuntimeError(
            "refusing to bind an ArtifactPassport to an unverified (FAIL) artifact"
        )
    from nexus_ai_agent.creative.artifact_passport import build_passport

    output_sha = hashlib.sha256(png_bytes).hexdigest()
    profile = hashlib.sha256(operation_id.encode("utf-8")).hexdigest()
    manifest = hashlib.sha256(
        json.dumps(dict(sorted(metrics.items())), sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    passport = build_passport(
        job_id=job_id,
        project_id=project_id,
        source_sha256=input_sha256,
        manifest_sha256=manifest,
        render_profile_hash=profile,
        asset_merkle_root=input_sha256,
        total_asset_leaves=1,
        output_rel_path=f"{operation_id.replace('.', '/')}.png",
        output_size_bytes=len(png_bytes),
        output_sha256=output_sha,
        probed_duration_s=1.0 / 24.0,
        verifier_status="PASS" if passed else "FAIL",
        created_at_unix_s=0.0,
        shot_hashes=(input_sha256,),
        signing_key=signing_key,
    )
    return MappingProxyType(dict(passport))


def _native_catalog_operations() -> tuple[str, ...]:
    try:
        return tuple(sorted(catalog_registry().list_operations()))
    except Exception as exc:  # pragma: no cover - the pack registry is static
        raise PortraitPipelineError(f"native portrait registry is unavailable: {exc}") from exc


def run_portrait_pipeline(
    frame: PortraitFrame,
    *,
    operations: tuple[str, ...] = PORTRAIT_OPERATION_IDS,
    signing_key: bytes | bytearray | None = None,
    clock_ns: Callable[[], int] | None = None,
) -> PortraitPipelineReport:
    """Run every requested operation on the same frame; fail closed on any violation."""
    for operation_id in operations:
        if operation_id not in _OPERATION_TABLE:
            raise PortraitPipelineError(f"unknown portrait operation {operation_id!r}")
    started = 0 if clock_ns is None else clock_ns()
    results: list[PortraitOperationResult] = []
    for operation_id in operations:
        results.append(
            execute_portrait_operation(
                operation_id,
                frame,
                signing_key=signing_key,
                clock_ns=clock_ns,
                require_pass=True,
            )
        )
    composite = hashlib.sha256(
        b"".join(bytes.fromhex(r.output_sha256) for r in results)
    ).hexdigest()
    return PortraitPipelineReport(
        results=tuple(results),
        composite_sha256=composite,
        all_passed=True,
        total_elapsed_ns=0 if clock_ns is None else max(0, clock_ns() - started),
        native_catalog_operations=_native_catalog_operations(),
    )


def write_result_png(result: PortraitOperationResult, frame: PortraitFrame, path: Path) -> Path:
    """Materialise the verified PNG bytes of ``result`` (deterministic re-encode)."""
    png = result.png_bytes
    if hashlib.sha256(png).hexdigest() != result.output_sha256:
        raise PortraitPipelineError(
            f"{result.operation_id}: PNG bytes do not match the verified digest"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    return path
