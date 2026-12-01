"""Deterministic synthetic media used by the Wave 9 tests (no mocks)."""

from __future__ import annotations

from fractions import Fraction

import numpy as np

FRAME_RATE = Fraction(24, 1)
SAMPLE_RATE = 48000
FRAME_COUNT = 6
HEIGHT = 40
WIDTH = 56


def synthetic_frames(
    *, frame_count: int = FRAME_COUNT, height: int = HEIGHT, width: int = WIDTH
) -> np.ndarray:
    """A deterministic scene: sky over ground, a bright face blob, fine noise."""
    rng = np.random.default_rng(20261201)
    ys = np.linspace(0.0, 1.0, height)[:, None]
    xs = np.linspace(0.0, 1.0, width)[None, :]
    sky = np.stack(
        [0.30 + 0.10 * (1 - ys), 0.52 + 0.10 * (1 - ys), 0.86 + 0.08 * (1 - ys)], axis=-1
    ) * np.ones((1, width, 1))
    ground = np.stack([0.46 + 0.10 * ys, 0.34 + 0.08 * ys, 0.20 + 0.06 * ys], axis=-1) * np.ones(
        (1, width, 1)
    )
    horizon = int(height * 0.45)
    base = np.where(np.arange(height)[:, None, None] < horizon, sky, ground)
    base = base + 0.04 * rng.standard_normal((height, width, 3))
    base = base + 0.16 * np.exp(-(((ys - 0.62) / 0.14) ** 2 + ((xs - 0.50) / 0.10) ** 2))[..., None]
    frames = np.zeros((frame_count, height, width, 3), dtype=np.uint8)
    for index in range(frame_count):
        frames[index] = np.clip(base * 255.0 + 6.0 * index, 0.0, 255.0).astype(np.uint8)
    return frames


def synthetic_audio(seconds: float = 0.6) -> np.ndarray:
    """A deterministic stereo tone plus low-level noise, inside [-1, 1]."""
    rng = np.random.default_rng(20261202)
    count = int(SAMPLE_RATE * seconds)
    time = np.arange(count) / SAMPLE_RATE
    left = 0.25 * np.sin(2 * np.pi * 440.0 * time) + 0.01 * rng.standard_normal(count)
    right = 0.20 * np.cos(2 * np.pi * 660.0 * time) + 0.01 * rng.standard_normal(count)
    return np.clip(np.stack([left, right], axis=1), -1.0, 1.0)
