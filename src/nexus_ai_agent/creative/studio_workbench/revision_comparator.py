"""Revision comparison: Myers diff, visual delta, and audio delta (Wave 3).

* Structural Myers O(ND) edit-script diff over :class:`RationalTimeline`
  clip sequences (``ADDED`` / ``REMOVED`` / ``MODIFIED_TIMING`` /
  ``UNCHANGED``).
* Visual frame comparison: PSNR, global SSIM, and mean CIEDE2000.
* Audio comparison: LUFS delta, true-peak delta, spectral-centroid shift.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any

import numpy as np

__all__ = [
    "AudioRevisionDelta",
    "ClipDiffOp",
    "DiffOp",
    "VisualRevisionDelta",
    "compare_clip_sequences",
    "compare_timelines",
    "compute_audio_revision_delta",
    "compute_visual_revision_delta",
]


class DiffOp(str, Enum):
    """One edit-script operation."""

    ADDED = "added"
    REMOVED = "removed"
    MODIFIED_TIMING = "modified_timing"
    UNCHANGED = "unchanged"


@dataclass(frozen=True)
class ClipDiffOp:
    """One classified diff operation."""

    op: DiffOp
    clip_id: str
    reference_index: int
    candidate_index: int


@dataclass(frozen=True)
class VisualRevisionDelta:
    """Visual comparison between a reference and a candidate frame."""

    psnr_db: float
    ssim: float
    mean_delta_e00: float
    max_delta_e00: float
    mse: float


@dataclass(frozen=True)
class AudioRevisionDelta:
    """Audio comparison between a reference and a candidate signal."""

    ref_lufs: float
    cand_lufs: float
    lufs_delta: float
    ref_true_peak_dbtp: float
    cand_true_peak_dbtp: float
    true_peak_delta: float
    ref_centroid_hz: float
    cand_centroid_hz: float
    centroid_shift_hz: float


def _myers_edit_script(
    reference: tuple[str, ...], candidate: tuple[str, ...]
) -> tuple[tuple[int, int], ...]:
    """Myers O(ND) greedy alignment; returns matched (ref_idx, cand_idx) pairs."""
    n, m = len(reference), len(candidate)
    if n == 0 or m == 0:
        return ()
    max_d = n + m
    trace: list[dict[int, int]] = []
    v: dict[int, int] = {1: 0}
    found_d = -1
    # Myers always terminates with a match at ``d <= n + m``, so the loop
    # cannot fall through: the exit is always the explicit ``break`` below.
    for d in range(max_d + 1):  # pragma: no branch
        trace.append(dict(v))
        for k in range(-d, d + 1, 2):
            if k == -d or (k != d and v.get(k - 1, -1) < v.get(k + 1, -1)):
                x = v.get(k + 1, 0)
            else:
                x = v.get(k - 1, 0) + 1
            y = x - k
            while x < n and y < m and reference[x] == candidate[y]:
                x += 1
                y += 1
            v[k] = x
            if x >= n and y >= m:
                found_d = d
                break
        if found_d >= 0:
            break
    # Myers terminates with ``found_d >= 0``: at ``d == n + m`` the farthest
    # reaching path necessarily touches ``(n, m)``.
    # Backtrack through the trace to recover the diagonal (match) path.
    pairs: list[tuple[int, int]] = []
    x, y = n, m
    for d in range(found_d, 0, -1):
        prev_v = trace[d]
        k = x - y
        if k == -d or (k != d and prev_v.get(k - 1, -1) < prev_v.get(k + 1, -1)):
            prev_k = k + 1
        else:
            prev_k = k - 1
        prev_x = prev_v.get(prev_k, 0)
        prev_y = prev_x - prev_k
        while x > prev_x and y > prev_y:
            pairs.append((x - 1, y - 1))
            x -= 1
            y -= 1
        # ``d >= 1`` here (the loop stops before 0), so the edit step is real.
        if prev_k == k + 1:
            y -= 1
        else:
            x -= 1
    while x > 0 and y > 0:
        pairs.append((x - 1, y - 1))
        x -= 1
        y -= 1
    pairs.reverse()
    return tuple(pairs)


def compare_clip_sequences(
    reference_ids: tuple[str, ...], candidate_ids: tuple[str, ...]
) -> tuple[ClipDiffOp, ...]:
    """Myers diff over clip-id sequences (no timing information)."""
    reference = tuple(reference_ids)
    candidate = tuple(candidate_ids)
    matched = _myers_edit_script(reference, candidate)
    matched_ref = {ref_idx for ref_idx, _ in matched}
    matched_cand = {cand_idx for _, cand_idx in matched}
    ops: list[ClipDiffOp] = []
    for ref_idx, clip_id in enumerate(reference):
        if ref_idx in matched_ref:
            cand_idx = next(c for r, c in matched if r == ref_idx)
            ops.append(ClipDiffOp(DiffOp.UNCHANGED, clip_id, ref_idx, cand_idx))
        else:
            ops.append(ClipDiffOp(DiffOp.REMOVED, clip_id, ref_idx, -1))
    for cand_idx, clip_id in enumerate(candidate):
        if cand_idx not in matched_cand:
            ops.append(ClipDiffOp(DiffOp.ADDED, clip_id, -1, cand_idx))
    return tuple(ops)


def compare_timelines(reference: Any, candidate: Any) -> tuple[ClipDiffOp, ...]:
    """Myers diff over timelines, classifying timing changes as MODIFIED_TIMING."""
    from nexus_ai_agent.creative.studio_workbench.timeline_calculus import RationalTimeline

    if not isinstance(reference, RationalTimeline) or not isinstance(candidate, RationalTimeline):
        raise TypeError("reference and candidate must be RationalTimeline instances")
    ref_ids = tuple(clip.clip_id for clip in reference.clips)
    cand_ids = tuple(clip.clip_id for clip in candidate.clips)
    base = compare_clip_sequences(ref_ids, cand_ids)
    ref_by_id = {clip.clip_id: clip for clip in reference.clips}
    cand_by_id = {clip.clip_id: clip for clip in candidate.clips}
    ops: list[ClipDiffOp] = []
    for op in base:
        if op.op is DiffOp.UNCHANGED:
            ref_clip = ref_by_id[op.clip_id]
            cand_clip = cand_by_id[op.clip_id]
            if (
                ref_clip.timeline_start != cand_clip.timeline_start
                or ref_clip.source_span.duration != cand_clip.source_span.duration
                or ref_clip.track_kind is not cand_clip.track_kind
            ):
                ops.append(
                    ClipDiffOp(
                        DiffOp.MODIFIED_TIMING, op.clip_id, op.reference_index, op.candidate_index
                    )
                )
            else:
                ops.append(op)
        else:
            ops.append(op)
    return tuple(ops)


def _as_unit_frame(frame: np.ndarray, name: str) -> np.ndarray:
    if not isinstance(frame, np.ndarray):
        raise TypeError(f"{name} must be a numpy ndarray")
    if frame.ndim != 3 or frame.shape[2] != 3:
        raise ValueError(f"{name} must have shape (H, W, 3)")
    if frame.size == 0:
        raise ValueError(f"{name} must be non-empty")
    if frame.dtype == np.uint8:
        return frame.astype(np.float64) / 255.0
    data = np.asarray(frame, dtype=np.float64)
    if not np.isfinite(data).all():
        raise ValueError(f"{name} must contain only finite values")
    return np.clip(data, 0.0, 1.0)


def _rgb_to_lab(rgb: np.ndarray) -> np.ndarray:
    """Linear RGB (already in [0, 1]) -> CIE L*a*b* (D65)."""
    matrix = np.array(
        [[0.4124, 0.3576, 0.1805], [0.2126, 0.7152, 0.0722], [0.0193, 0.1192, 0.9505]],
        dtype=np.float64,
    )
    xyz = rgb @ matrix.T
    white = np.array([0.95047, 1.0, 1.08883], dtype=np.float64)
    scaled = xyz / white

    def _f(t: np.ndarray) -> np.ndarray:
        return np.where(t > 0.008856, np.cbrt(t), 7.787 * t + 16.0 / 116.0)

    fx, fy, fz = _f(scaled[:, :, 0]), _f(scaled[:, :, 1]), _f(scaled[:, :, 2])
    lab = np.empty_like(rgb)
    lab[:, :, 0] = 116.0 * fy - 16.0
    lab[:, :, 1] = 500.0 * (fx - fy)
    lab[:, :, 2] = 200.0 * (fy - fz)
    return lab


def _delta_e00(lab1: np.ndarray, lab2: np.ndarray) -> np.ndarray:
    """CIEDE2000 per-pixel color difference."""
    l1, a1, b1 = lab1[:, :, 0], lab1[:, :, 1], lab1[:, :, 2]
    l2, a2, b2 = lab2[:, :, 0], lab2[:, :, 1], lab2[:, :, 2]
    c1 = np.sqrt(a1**2 + b1**2)
    c2 = np.sqrt(a2**2 + b2**2)
    c_bar = (c1 + c2) / 2.0
    g = 0.5 * (1.0 - np.sqrt(c_bar**7 / (c_bar**7 + 25.0**7)))
    a1p = a1 * (1.0 + g)
    a2p = a2 * (1.0 + g)
    c1p = np.sqrt(a1p**2 + b1**2)
    c2p = np.sqrt(a2p**2 + b2**2)

    def _hue(a: np.ndarray, b: np.ndarray) -> np.ndarray:
        return np.where((a == 0.0) & (b == 0.0), 0.0, np.degrees(np.arctan2(b, a)) % 360.0)

    h1p = _hue(a1p, b1)
    h2p = _hue(a2p, b2)
    delta_lp = l2 - l1
    delta_cp = c2p - c1p
    dhp = np.where(
        (c1p * c2p) == 0.0,
        0.0,
        np.where(
            np.abs(h2p - h1p) <= 180.0,
            h2p - h1p,
            np.where(h2p - h1p > 180.0, h2p - h1p - 360.0, h2p - h1p + 360.0),
        ),
    )
    delta_hp = 2.0 * np.sqrt(c1p * c2p) * np.sin(np.radians(dhp) / 2.0)
    l_bar_p = (l1 + l2) / 2.0
    c_bar_p = (c1p + c2p) / 2.0
    h_bar_p = np.where(
        (c1p * c2p) == 0.0,
        h1p + h2p,
        np.where(
            np.abs(h1p - h2p) <= 180.0,
            (h1p + h2p) / 2.0,
            np.where(h1p + h2p < 360.0, (h1p + h2p + 360.0) / 2.0, (h1p + h2p - 360.0) / 2.0),
        ),
    )
    t = (
        1.0
        - 0.17 * np.cos(np.radians(h_bar_p - 30.0))
        + 0.24 * np.cos(np.radians(2.0 * h_bar_p))
        + 0.32 * np.cos(np.radians(3.0 * h_bar_p + 6.0))
        - 0.20 * np.cos(np.radians(4.0 * h_bar_p - 63.0))
    )
    delta_theta = 30.0 * np.exp(-(((h_bar_p - 275.0) / 25.0) ** 2))
    r_c = 2.0 * np.sqrt(c_bar_p**7 / (c_bar_p**7 + 25.0**7))
    s_l = 1.0 + (0.015 * (l_bar_p - 50.0) ** 2) / np.sqrt(20.0 + (l_bar_p - 50.0) ** 2)
    s_c = 1.0 + 0.045 * c_bar_p
    s_h = 1.0 + 0.015 * c_bar_p * t
    r_t = -r_c * np.sin(np.radians(2.0 * delta_theta))
    return np.asarray(
        np.sqrt(
            (delta_lp / s_l) ** 2
            + (delta_cp / s_c) ** 2
            + (delta_hp / s_h) ** 2
            + r_t * (delta_cp / s_c) * (delta_hp / s_h)
        ),
        dtype=np.float64,
    )


def compute_visual_revision_delta(
    reference_frame: np.ndarray, candidate_frame: np.ndarray
) -> VisualRevisionDelta:
    """PSNR, global SSIM, and mean CIEDE2000 between two frames."""
    ref = _as_unit_frame(reference_frame, "reference_frame")
    cand = _as_unit_frame(candidate_frame, "candidate_frame")
    if ref.shape != cand.shape:
        raise ValueError("reference and candidate frames must have the same shape")
    diff = ref - cand
    mse = float(np.mean(diff**2))
    psnr = float("inf") if mse == 0.0 else 10.0 * math.log10(1.0 / mse)
    ref_gray = 0.2126 * ref[:, :, 0] + 0.7152 * ref[:, :, 1] + 0.0722 * ref[:, :, 2]
    cand_gray = 0.2126 * cand[:, :, 0] + 0.7152 * cand[:, :, 1] + 0.0722 * cand[:, :, 2]
    mu_x, mu_y = float(ref_gray.mean()), float(cand_gray.mean())
    sigma_x = float(ref_gray.std())
    sigma_y = float(cand_gray.std())
    sigma_xy = float(np.mean((ref_gray - mu_x) * (cand_gray - mu_y)))
    c1, c2 = 0.01**2, 0.03**2
    ssim = ((2.0 * mu_x * mu_y + c1) * (2.0 * sigma_xy + c2)) / (
        (mu_x**2 + mu_y**2 + c1) * (sigma_x**2 + sigma_y**2 + c2)
    )
    delta_e = _delta_e00(_rgb_to_lab(ref), _rgb_to_lab(cand))
    return VisualRevisionDelta(
        psnr_db=psnr,
        ssim=float(ssim),
        mean_delta_e00=float(delta_e.mean()),
        max_delta_e00=float(delta_e.max()),
        mse=mse,
    )


def _as_audio(audio: np.ndarray, name: str) -> np.ndarray:
    if not isinstance(audio, np.ndarray):
        raise TypeError(f"{name} must be a numpy ndarray")
    data = np.asarray(audio, dtype=np.float64).reshape(-1)
    if data.size == 0:
        raise ValueError(f"{name} must be non-empty")
    if not np.isfinite(data).all():
        raise ValueError(f"{name} must contain only finite values")
    return data


def _lufs(audio: np.ndarray) -> float:
    mean_square = float(np.mean(audio**2))
    if mean_square <= 0.0:
        return float("-inf")
    return -0.691 + 10.0 * math.log10(mean_square)


def _true_peak(audio: np.ndarray) -> float:
    oversampled = np.repeat(audio, 4)
    peak = float(np.max(np.abs(oversampled))) if oversampled.size else 0.0
    if peak <= 0.0:
        return float("-inf")
    return 20.0 * math.log10(peak)


def _centroid(audio: np.ndarray, sample_rate: float) -> float:
    spectrum = np.abs(np.fft.rfft(audio))
    freqs = np.fft.rfftfreq(audio.size, d=1.0 / sample_rate)
    total = float(spectrum.sum())
    if total <= 0.0:
        return 0.0
    return float(np.sum(freqs * spectrum) / total)


def compute_audio_revision_delta(
    reference_audio: np.ndarray, candidate_audio: np.ndarray, sample_rate: float
) -> AudioRevisionDelta:
    """LUFS delta, true-peak delta, and spectral-centroid shift."""
    if (
        isinstance(sample_rate, bool)
        or not isinstance(sample_rate, (int, float))
        or float(sample_rate) <= 0.0
    ):
        raise ValueError("sample_rate must be > 0")
    ref = _as_audio(reference_audio, "reference_audio")
    cand = _as_audio(candidate_audio, "candidate_audio")
    rate = float(sample_rate)
    ref_lufs, cand_lufs = _lufs(ref), _lufs(cand)
    ref_peak, cand_peak = _true_peak(ref), _true_peak(cand)
    ref_centroid, cand_centroid = _centroid(ref, rate), _centroid(cand, rate)
    return AudioRevisionDelta(
        ref_lufs=ref_lufs,
        cand_lufs=cand_lufs,
        lufs_delta=cand_lufs - ref_lufs,
        ref_true_peak_dbtp=ref_peak,
        cand_true_peak_dbtp=cand_peak,
        true_peak_delta=cand_peak - ref_peak,
        ref_centroid_hz=ref_centroid,
        cand_centroid_hz=cand_centroid,
        centroid_shift_hz=cand_centroid - ref_centroid,
    )
