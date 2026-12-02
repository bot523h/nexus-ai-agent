"""Projective viewer geometry and ITU-R BT.709/BT.2020 colorimetric scopes.

Wave 2: a 3x3 homogeneous viewer transform ``H`` in PGL(3, R) with an
analytical inverse and a condition-number guard, plus broadcast scopes
(luma waveform, RGB parade, CbCr vectorscope) and CIE 1976 gamut compliance
via barycentric point-in-triangle inclusion in ``(u', v')`` chromaticity.

All scope math uses exact luma coefficients
(``Y709 = 0.2126 R + 0.7152 G + 0.0722 B``,
``Y2020 = 0.2627 R + 0.6780 G + 0.0593 B``) with Kahan–Neumaier compensated
summation for means.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Literal

import numpy as np

__all__ = [
    "GamutComplianceReport",
    "GamutStatus",
    "RGBParadeReport",
    "VectorscopeReport",
    "ViewerViewportTransform",
    "WaveformScopeReport",
    "compute_luma_waveform",
    "compute_rgb_parade",
    "compute_vectorscope_cbcr",
    "verify_cie1976_gamut_compliance",
]

_MAX_CONDITION = 1e6
#: Barycentric tolerance: the standard RGB->XYZ matrices and primaries are
#: published rounded to 4 decimals, so exact primaries land ~1e-4 outside
#: the rounded triangle.  1e-3 keeps boundary primaries in-gamut while
#: still rejecting genuinely out-of-gamut HDR colors.
_EPSILON = 1e-3

_LUMA_709 = (0.2126, 0.7152, 0.0722)
_LUMA_2020 = (0.2627, 0.6780, 0.0593)

#: CIE 1931 (x, y) primaries per gamut.
_PRIMARIES_XY: dict[str, tuple[tuple[float, float], tuple[float, float], tuple[float, float]]] = {
    "BT709": ((0.64, 0.33), (0.30, 0.60), (0.15, 0.06)),
    "DCI_P3": ((0.68, 0.32), (0.265, 0.69), (0.15, 0.06)),
    "BT2020": ((0.708, 0.292), (0.170, 0.797), (0.131, 0.046)),
}

#: Linear RGB -> CIE XYZ matrices (D65 white).
_RGB_TO_XYZ: dict[str, np.ndarray] = {
    "BT709": np.array(
        [[0.4124, 0.3576, 0.1805], [0.2126, 0.7152, 0.0722], [0.0193, 0.1192, 0.9505]],
        dtype=np.float64,
    ),
    "DCI_P3": np.array(
        [[0.486571, 0.265667, 0.198819], [0.229115, 0.691738, 0.079257], [0.0, 0.045111, 0.204043]],
        dtype=np.float64,
    ),
    "BT2020": np.array(
        [[0.636958, 0.144617, 0.168881], [0.262700, 0.678000, 0.059300], [0.0, 0.028073, 1.060754]],
        dtype=np.float64,
    ),
}


class GamutStatus(str, Enum):
    """Epistemic status of a gamut-compliance check."""

    PASS = "pass"
    OUT_OF_GAMUT = "out_of_gamut"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


@dataclass(frozen=True)
class WaveformScopeReport:
    """Luma waveform histogram over ``bins`` equal bins in [0, 1]."""

    standard: str
    bins: int
    histogram: tuple[int, ...]
    mean_luma: float
    max_luma: float
    min_luma: float
    peak_bin: int
    total_pixels: int


@dataclass(frozen=True)
class RGBParadeReport:
    """Per-channel waveform histograms."""

    bins: int
    r_histogram: tuple[int, ...]
    g_histogram: tuple[int, ...]
    b_histogram: tuple[int, ...]
    r_mean: float
    g_mean: float
    b_mean: float
    total_pixels: int


@dataclass(frozen=True)
class VectorscopeReport:
    """CbCr chrominance histogram and skin-tone alignment."""

    grid_size: int
    histogram: tuple[tuple[int, ...], ...]
    mean_cb: float
    mean_cr: float
    skin_tone_angle_deg: float
    skin_tone_alignment_deg: float
    saturation_excursion_fraction: float
    has_excursion: bool


@dataclass(frozen=True)
class GamutComplianceReport:
    """CIE 1976 gamut-compliance verdict."""

    target_gamut: str
    total_pixels: int
    out_of_gamut_pixels: int
    out_of_gamut_fraction: float
    status: GamutStatus
    epsilon: float


def _kahan_mean(values: np.ndarray) -> float:
    """Kahan–Neumaier compensated mean of a float array."""
    total = 0.0
    compensation = 0.0
    for value in values.reshape(-1):
        y = float(value) - compensation
        t = total + y
        compensation = (t - total) - y
        total = t
    count = int(values.size)
    if count == 0:
        return 0.0
    return total / count


def _as_unit_rgb(rgb_frame: np.ndarray) -> np.ndarray:
    """Validate an RGB frame and return float64 in [0, 1] with shape (H, W, 3)."""
    if not isinstance(rgb_frame, np.ndarray):
        raise TypeError("rgb_frame must be a numpy ndarray")
    if rgb_frame.ndim != 3 or rgb_frame.shape[2] != 3:
        raise ValueError("rgb_frame must have shape (H, W, 3)")
    if rgb_frame.size == 0:
        raise ValueError("rgb_frame must be non-empty")
    if rgb_frame.dtype == np.uint8:
        return rgb_frame.astype(np.float64) / 255.0
    data = np.asarray(rgb_frame, dtype=np.float64)
    if not np.isfinite(data).all():
        raise ValueError("rgb_frame must contain only finite values")
    return np.clip(data, 0.0, 1.0)


def _require_bins(bins: int) -> int:
    if isinstance(bins, bool) or not isinstance(bins, int) or bins <= 0:
        raise ValueError("bins must be a positive int")
    return bins


def _require_grid(grid_size: int) -> int:
    if isinstance(grid_size, bool) or not isinstance(grid_size, int) or grid_size <= 0:
        raise ValueError("grid_size must be a positive int")
    return grid_size


def compute_luma_waveform(
    rgb_frame: np.ndarray,
    standard: Literal["BT709", "BT2020"] = "BT709",
    bins: int = 256,
) -> WaveformScopeReport:
    """Luma waveform histogram with exact standard coefficients."""
    if standard not in ("BT709", "BT2020"):
        raise ValueError("standard must be 'BT709' or 'BT2020'")
    _require_bins(bins)
    rgb = _as_unit_rgb(rgb_frame)
    coeffs = _LUMA_709 if standard == "BT709" else _LUMA_2020
    luma = coeffs[0] * rgb[:, :, 0] + coeffs[1] * rgb[:, :, 1] + coeffs[2] * rgb[:, :, 2]
    histogram, _ = np.histogram(luma, bins=bins, range=(0.0, 1.0))
    return WaveformScopeReport(
        standard=standard,
        bins=bins,
        histogram=tuple(int(v) for v in histogram),
        mean_luma=_kahan_mean(luma),
        max_luma=float(luma.max()),
        min_luma=float(luma.min()),
        peak_bin=int(np.argmax(histogram)),
        total_pixels=int(luma.size),
    )


def compute_rgb_parade(rgb_frame: np.ndarray, bins: int = 256) -> RGBParadeReport:
    """Per-channel RGB parade histograms and compensated means."""
    _require_bins(bins)
    rgb = _as_unit_rgb(rgb_frame)
    histograms = []
    means = []
    for channel in range(3):
        plane = rgb[:, :, channel]
        histogram, _ = np.histogram(plane, bins=bins, range=(0.0, 1.0))
        histograms.append(tuple(int(v) for v in histogram))
        means.append(_kahan_mean(plane))
    return RGBParadeReport(
        bins=bins,
        r_histogram=histograms[0],
        g_histogram=histograms[1],
        b_histogram=histograms[2],
        r_mean=means[0],
        g_mean=means[1],
        b_mean=means[2],
        total_pixels=int(rgb.shape[0] * rgb.shape[1]),
    )


def compute_vectorscope_cbcr(rgb_frame: np.ndarray, grid_size: int = 128) -> VectorscopeReport:
    """CbCr chrominance histogram, skin-tone I-line angle, excursion flags."""
    _require_grid(grid_size)
    rgb = _as_unit_rgb(rgb_frame)
    kb, kr = _LUMA_709[2], _LUMA_709[0]
    luma = _LUMA_709[0] * rgb[:, :, 0] + _LUMA_709[1] * rgb[:, :, 1] + _LUMA_709[2] * rgb[:, :, 2]
    cb = 0.5 / (1.0 - kb) * (rgb[:, :, 2] - luma) + 0.5
    cr = 0.5 / (1.0 - kr) * (rgb[:, :, 0] - luma) + 0.5
    histogram, _, _ = np.histogram2d(
        cb.reshape(-1), cr.reshape(-1), bins=grid_size, range=[[0.0, 1.0], [0.0, 1.0]]
    )
    mean_cb = _kahan_mean(cb)
    mean_cr = _kahan_mean(cr)
    angle = math.degrees(math.atan2(mean_cr - 0.5, mean_cb - 0.5))
    if angle < 0.0:
        angle += 360.0
    # Skin-tone I-line reference for BT.709 is approximately 123 degrees.
    alignment = abs(angle - 123.0)
    radius_sq = (cb - 0.5) ** 2 + (cr - 0.5) ** 2
    excursion = float(np.count_nonzero(radius_sq > 0.25)) / float(cb.size)
    return VectorscopeReport(
        grid_size=grid_size,
        histogram=tuple(tuple(int(v) for v in row) for row in histogram),
        mean_cb=mean_cb,
        mean_cr=mean_cr,
        skin_tone_angle_deg=angle,
        skin_tone_alignment_deg=alignment,
        saturation_excursion_fraction=excursion,
        has_excursion=excursion > 0.0,
    )


def _xy_to_uvprime(x: float, y: float) -> tuple[float, float]:
    denom = -2.0 * x + 12.0 * y + 3.0
    return (4.0 * x / denom, 9.0 * y / denom)


def _barycentric_inside(u: float, v: float, triangle: tuple[tuple[float, float], ...]) -> bool:
    (x1, y1), (x2, y2), (x3, y3) = triangle
    denom = (y2 - y3) * (x1 - x3) + (x3 - x2) * (y1 - y3)
    if abs(denom) < 1e-12:
        return False
    lam1 = ((y2 - y3) * (u - x3) + (x3 - x2) * (v - y3)) / denom
    lam2 = ((y3 - y1) * (u - x3) + (x1 - x3) * (v - y3)) / denom
    lam3 = 1.0 - lam1 - lam2
    return lam1 >= -_EPSILON and lam2 >= -_EPSILON and lam3 >= -_EPSILON


def verify_cie1976_gamut_compliance(
    rgb_frame: np.ndarray,
    target_gamut: Literal["BT709", "DCI_P3", "BT2020"],
) -> GamutComplianceReport:
    """Barycentric (u', v') inclusion against the target primaries."""
    if target_gamut not in ("BT709", "DCI_P3", "BT2020"):
        raise ValueError("target_gamut must be 'BT709', 'DCI_P3', or 'BT2020'")
    if not isinstance(rgb_frame, np.ndarray):
        raise TypeError("rgb_frame must be a numpy ndarray")
    if rgb_frame.ndim != 3 or rgb_frame.shape[2] != 3:
        raise ValueError("rgb_frame must have shape (H, W, 3)")
    total = int(rgb_frame.shape[0] * rgb_frame.shape[1])
    if total == 0:
        return GamutComplianceReport(
            target_gamut=target_gamut,
            total_pixels=0,
            out_of_gamut_pixels=0,
            out_of_gamut_fraction=0.0,
            status=GamutStatus.INSUFFICIENT_EVIDENCE,
            epsilon=_EPSILON,
        )
    # HDR float frames may carry out-of-range components (negative or > 1)
    # from a wider-gamut pipeline; those are exactly the colors that can
    # fall outside the target triangle, so do NOT clip here.
    if rgb_frame.dtype == np.uint8:
        rgb = rgb_frame.astype(np.float64) / 255.0
    else:
        rgb = np.asarray(rgb_frame, dtype=np.float64)
        if not np.isfinite(rgb).all():
            raise ValueError("rgb_frame must contain only finite values")
    matrix = _RGB_TO_XYZ[target_gamut]
    xyz = rgb @ matrix.T
    triangle = tuple(_xy_to_uvprime(x, y) for x, y in _PRIMARIES_XY[target_gamut])
    out_of_gamut = 0
    non_black = 0
    height, width = rgb.shape[0], rgb.shape[1]
    for row in range(height):
        for col in range(width):
            x_val, y_val, z_val = (
                float(xyz[row, col, 0]),
                float(xyz[row, col, 1]),
                float(xyz[row, col, 2]),
            )
            denom = x_val + 15.0 * y_val + 3.0 * z_val
            if denom == 0.0:
                continue  # pure black: achromatic, in-gamut
            non_black += 1
            if denom < 0.0:
                out_of_gamut += 1
                continue
            u_prime = 4.0 * x_val / denom
            v_prime = 9.0 * y_val / denom
            if not _barycentric_inside(u_prime, v_prime, triangle):
                out_of_gamut += 1
    if non_black == 0:
        return GamutComplianceReport(
            target_gamut=target_gamut,
            total_pixels=total,
            out_of_gamut_pixels=0,
            out_of_gamut_fraction=0.0,
            status=GamutStatus.INSUFFICIENT_EVIDENCE,
            epsilon=_EPSILON,
        )
    fraction = out_of_gamut / total
    status = GamutStatus.PASS if out_of_gamut == 0 else GamutStatus.OUT_OF_GAMUT
    return GamutComplianceReport(
        target_gamut=target_gamut,
        total_pixels=total,
        out_of_gamut_pixels=out_of_gamut,
        out_of_gamut_fraction=fraction,
        status=status,
        epsilon=_EPSILON,
    )


@dataclass(frozen=True)
class ViewerViewportTransform:
    """A 3x3 homogeneous viewer transform ``H`` with analytical inverse."""

    matrix: tuple[
        tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]
    ]

    def __post_init__(self) -> None:
        if len(self.matrix) != 3 or any(len(row) != 3 for row in self.matrix):
            raise ValueError("matrix must be 3x3")
        flat = [float(v) for row in self.matrix for v in row]
        if not all(math.isfinite(v) for v in flat):
            raise ValueError("matrix entries must be finite")
        if abs(self.matrix[2][2]) < 1e-12:
            raise ValueError("matrix must be a valid homogeneous transform")
        array = np.array(self.matrix, dtype=np.float64)
        try:
            condition = float(np.linalg.cond(array))
        except np.linalg.LinAlgError as exc:
            raise ValueError("matrix is singular") from exc
        if not math.isfinite(condition) or condition > _MAX_CONDITION:
            raise ValueError(f"condition number {condition} exceeds {_MAX_CONDITION}")

    @classmethod
    def identity(cls) -> ViewerViewportTransform:
        return cls(((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)))

    @classmethod
    def from_matrix(cls, matrix: np.ndarray) -> ViewerViewportTransform:
        if not isinstance(matrix, np.ndarray) or matrix.shape != (3, 3):
            raise ValueError("matrix must be a 3x3 ndarray")
        rows = matrix.tolist()
        return cls(
            (
                (float(rows[0][0]), float(rows[0][1]), float(rows[0][2])),
                (float(rows[1][0]), float(rows[1][1]), float(rows[1][2])),
                (float(rows[2][0]), float(rows[2][1]), float(rows[2][2])),
            )
        )

    @classmethod
    def from_pan_zoom_rotation(
        cls, pan_x: float, pan_y: float, zoom: float, rotation_degrees: float
    ) -> ViewerViewportTransform:
        """``H = T(pan) * R(rotation) * S(zoom)``."""
        for name, value in (
            ("pan_x", pan_x),
            ("pan_y", pan_y),
            ("zoom", zoom),
            ("rotation_degrees", rotation_degrees),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise ValueError(f"{name} must be a finite number")
        if float(zoom) <= 0.0:
            raise ValueError("zoom must be > 0")
        theta = math.radians(float(rotation_degrees))
        cos_t, sin_t = math.cos(theta), math.sin(theta)
        zoom_f = float(zoom)
        matrix = (
            (zoom_f * cos_t, -zoom_f * sin_t, float(pan_x)),
            (zoom_f * sin_t, zoom_f * cos_t, float(pan_y)),
            (0.0, 0.0, 1.0),
        )
        return cls(matrix)

    @classmethod
    def from_letterbox(
        cls, canvas_w: float, canvas_h: float, frame_w: float, frame_h: float
    ) -> ViewerViewportTransform:
        """Uniform scale + centering that letterboxes/pillarboxes the frame."""
        for name, value in (
            ("canvas_w", canvas_w),
            ("canvas_h", canvas_h),
            ("frame_w", frame_w),
            ("frame_h", frame_h),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or float(value) <= 0.0
            ):
                raise ValueError(f"{name} must be > 0")
        scale = min(float(canvas_w) / float(frame_w), float(canvas_h) / float(frame_h))
        offset_x = (float(canvas_w) - scale * float(frame_w)) / 2.0
        offset_y = (float(canvas_h) - scale * float(frame_h)) / 2.0
        return cls(((scale, 0.0, offset_x), (0.0, scale, offset_y), (0.0, 0.0, 1.0)))

    @property
    def inverse(self) -> ViewerViewportTransform:
        array = np.array(self.matrix, dtype=np.float64)
        try:
            inverted = np.linalg.inv(array)
        except np.linalg.LinAlgError as exc:
            raise ValueError("matrix is singular") from exc
        return ViewerViewportTransform.from_matrix(inverted)

    @property
    def condition_number(self) -> float:
        return float(np.linalg.cond(np.array(self.matrix, dtype=np.float64)))

    def frame_to_canvas_coords(self, u: float, v: float) -> tuple[float, float]:
        """Map frame coordinates ``(u, v)`` to canvas coordinates via ``H``."""
        for name, value in (("u", u), ("v", v)):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise ValueError(f"{name} must be a finite number")
        m = self.matrix
        x = m[0][0] * float(u) + m[0][1] * float(v) + m[0][2]
        y = m[1][0] * float(u) + m[1][1] * float(v) + m[1][2]
        w = m[2][0] * float(u) + m[2][1] * float(v) + m[2][2]
        if abs(w) < 1e-12:
            raise ValueError("point maps to infinity")
        return (x / w, y / w)

    def canvas_to_frame_coords(self, x: float, y: float) -> tuple[float, float]:
        """Map canvas coordinates ``(x, y)`` to frame coordinates via ``H^-1``."""
        return self.inverse.frame_to_canvas_coords(x, y)

    def clip_roi_to_canvas(
        self, x0: float, y0: float, x1: float, y1: float, canvas_w: float, canvas_h: float
    ) -> tuple[float, float, float, float]:
        """Clip an ROI bounding box to ``[0, canvas_w] x [0, canvas_h]``."""
        for name, value in (
            ("x0", x0),
            ("y0", y0),
            ("x1", x1),
            ("y1", y1),
            ("canvas_w", canvas_w),
            ("canvas_h", canvas_h),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise ValueError(f"{name} must be a finite number")
        if float(canvas_w) <= 0.0 or float(canvas_h) <= 0.0:
            raise ValueError("canvas dimensions must be > 0")
        if float(x1) <= float(x0) or float(y1) <= float(y0):
            raise ValueError("ROI must have positive area")
        clipped = (
            min(max(float(x0), 0.0), float(canvas_w)),
            min(max(float(y0), 0.0), float(canvas_h)),
            min(max(float(x1), 0.0), float(canvas_w)),
            min(max(float(y1), 0.0), float(canvas_h)),
        )
        if clipped[2] <= clipped[0] or clipped[3] <= clipped[1]:
            raise ValueError("ROI does not intersect the canvas")
        return clipped
