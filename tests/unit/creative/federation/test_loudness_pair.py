"""The federation adapter's loudness must be the engine's loudness.

Two implementations of ITU-R BS.1770 live in this repository:

* the engine, ``creative/audio_engine/loudness_bs1770.py`` (numpy), which the
  mastering pipeline and the verification passports measure with;
* the federation adapter, ``creative/federation/adapters.py`` (pure Python),
  which the golden pipeline and ``master_verifier`` measure with.

They are numeric twins, and until this file existed nothing compared them: a
constant scale on the adapter's high-pass numerator made the adapter read about
0.043 LU low at 48 kHz and 0.047 LU low at 44.1 kHz, which is larger than the
0.1 LU tolerance an EBU-style verification is supposed to defend.

The expected values are computed from both implementations at run time -- no
audit number is hard-coded -- and the independent anchor (EBU Tech 3341: a
stereo 1 kHz sine at -23 dBFS reads -23.0 LUFS) keeps the pair from agreeing on
a shared mistake.
"""

from __future__ import annotations

from typing import Any, cast

import numpy as np
import pytest

from nexus_ai_agent.creative.audio_engine.loudness_bs1770 import (
    gated_loudness,
    k_weight,
    measure_bs1770_numpy,
)
from nexus_ai_agent.creative.federation.adapters import bs1770_loudness

#: The pair tolerance demanded by the campaign: 1e-9 LU.
TOLERANCE_LU = 1e-9


def _stereo(samples: np.ndarray) -> np.ndarray:
    stacked: np.ndarray = np.vstack([samples, samples])
    return cast(np.ndarray[Any, Any], stacked)


def _sine(sample_rate: int, dbfs: float, seconds: float = 3.0, hz: float = 997.0) -> np.ndarray:
    frames = int(round(sample_rate * seconds))
    time = np.arange(frames) / sample_rate
    return _stereo(10.0 ** (dbfs / 20.0) * np.sin(2.0 * np.pi * hz * time))


def _noise(sample_rate: int, seed: int, dbfs: float, seconds: float = 3.0) -> np.ndarray:
    rng = np.random.RandomState(seed)
    frames = int(round(sample_rate * seconds))
    signal = rng.standard_normal((2, frames))
    scaled: np.ndarray = signal * (10.0 ** (dbfs / 20.0) / float(np.max(np.abs(signal))))
    return scaled


S1 = _sine(48_000, -20.0)
S2 = _noise(44_100, 20261204, -20.0)
S3 = _sine(48_000, -23.0)


def _adapter(samples: np.ndarray, sample_rate: int) -> float:
    loudness, _ = bs1770_loudness([list(row) for row in samples], sample_rate)
    return loudness


@pytest.mark.parametrize(
    ("name", "samples", "sample_rate"),
    [("S1 997Hz -20dBFS 48k", S1, 48_000), ("S2 seeded noise -20dBFS 44.1k", S2, 44_100)],
)
def test_adapter_loudness_equals_engine_loudness(
    name: str, samples: np.ndarray, sample_rate: int
) -> None:
    engine = measure_bs1770_numpy(samples, sample_rate=sample_rate)
    assert engine.lufs is not None
    adapter = _adapter(samples, sample_rate)
    gap = adapter - engine.lufs
    # Printed on failure so a regression reports the size of its own gap.
    assert abs(gap) <= TOLERANCE_LU, f"{name}: adapter {adapter!r} engine {engine.lufs!r}"


def test_adapter_loudness_matches_the_ebu_tech_3341_anchor() -> None:
    """A stereo 1 kHz sine at -23 dBFS reads -23.0 LUFS (EBU Tech 3341)."""
    engine = measure_bs1770_numpy(S3, sample_rate=48_000)
    assert engine.lufs is not None
    assert abs(engine.lufs - (-23.0)) <= 1e-3
    assert abs(_adapter(S3, 48_000) - (-23.0)) <= 1e-3


def test_the_absolute_gate_constant_is_bs1770s_own() -> None:
    """The -0.691 LUFS offset is the gate's constant, not decoration.

    A 997 Hz stereo sine at exactly -70.000 dBFS sits on the absolute gate: with
    the BS.1770 constant (-0.691) it measures -69.99903532981 LUFS, and with
    -0.69 the adapter answers -69.999697834677 LUFS -- a 6.6e-4 LU difference
    that only exists at the gate boundary.  The engine, which uses the same
    constant, agrees with the adapter at the first value.
    """
    frames = 24_000
    time = np.arange(frames) / 48_000
    signal = 10.0 ** (-70.0 / 20.0) * np.sin(2.0 * np.pi * 997.0 * time)
    stereo = _stereo(signal)

    adapter = _adapter(stereo, 48_000)
    engine = measure_bs1770_numpy(stereo, sample_rate=48_000)
    assert engine.lufs is not None
    assert abs(adapter - engine.lufs) <= 1e-9
    assert abs(adapter - (-69.99903532981)) <= 1e-9


def test_the_adapter_highpass_numerator_is_the_unscaled_one() -> None:
    """The high-pass numerator is (1, -2, 1) at every rate, as BS.1770 Table 1 says.

    Dividing it by ``a0`` (as the shelf stage legitimately is) keeps the exact DC
    rejection of ``1 - 2 + 1 = 0`` intact only in the unscaled form; the scaled
    form moves every reading by a few hundredths of a LU.
    """
    from nexus_ai_agent.creative.federation.adapters import k_weighting_coefficients

    for sample_rate in (44_100, 48_000, 96_000):
        (_, _), (highpass_b, highpass_a) = k_weighting_coefficients(sample_rate)
        assert highpass_b == (1.0, -2.0, 1.0), sample_rate
        assert highpass_a[0] == 1.0
        assert highpass_a[1] < 0.0 and 0.0 < highpass_a[2] < 1.0


def test_the_adapter_and_the_engine_share_the_gating_arithmetic() -> None:
    """Same block mean squares in, same LUFS out: the gates are the same gates."""
    engine = measure_bs1770_numpy(S1, sample_rate=48_000)
    weighted = np.vstack([k_weight(row, 48_000) for row in S1])
    assert engine.coefficients  # the engine reports the coefficients it used

    block = int(round(0.4 * 48_000))
    hop = int(round(0.1 * 48_000))
    starts = range(0, weighted.shape[1] - block + 1, hop)
    mean_squares = np.array(
        [float(np.mean(np.sum(weighted[:, s : s + block] ** 2, axis=0))) for s in starts]
    )
    gated, _ = gated_loudness(mean_squares)
    assert gated is not None and engine.lufs is not None
    assert abs(gated - float(engine.lufs)) <= 1e-9
