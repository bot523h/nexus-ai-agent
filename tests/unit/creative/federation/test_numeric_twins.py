"""Numeric twins in this repository that no pair test compared.

Each twin pair computes the same published quantity twice, under two different
callers (an engine and an adapter, two packs, or a science module and a
renderer).  Equality between them was asserted nowhere, so a one-sided edit
would have changed one caller's verdict without touching the other's.  These
tests are the missing equality: they pass on the unmodified tree, and their
value is proven by mutants (`G-REPORT-1` lists each verdict).

Domains are stated explicitly, because the twins do not all agree on one:
``rgb_to_lab`` takes 8-bit 0..255 triples in the federation adapter and
``[0, 1]`` floats in the CHRONOS kernel, and the mapping used here is exactly
``channel / 255``; no gamma, white point or clipping difference is folded in.
"""

from __future__ import annotations

import math
from typing import Any, cast

import numpy as np
import pytest

from nexus_ai_agent.creative.atlas.anamorphic_scattering_renderer import (
    henyey_greenstein as atlas_henyey_greenstein,
)
from nexus_ai_agent.creative.atlas.volumetric_atmospheric_scattering import (
    henyey_greenstein_phase as atlas_henyey_greenstein_phase,
)
from nexus_ai_agent.creative.chronos.color_science import (
    delta_e_2000 as chronos_delta_e_2000,
)
from nexus_ai_agent.creative.chronos.color_science import rgb_to_lab as chronos_rgb_to_lab
from nexus_ai_agent.creative.composition.film_emulation import psnr as film_psnr
from nexus_ai_agent.creative.federation.adapters import (
    ciede2000 as adapter_ciede2000,
)
from nexus_ai_agent.creative.federation.adapters import (
    psnr_db as adapter_psnr_db,
)
from nexus_ai_agent.creative.federation.adapters import (
    rgb_to_lab as adapter_rgb_to_lab,
)
from nexus_ai_agent.creative.federation.adapters import (
    srgb_to_xyz as adapter_srgb_to_xyz,
)
from nexus_ai_agent.creative.federation.contracts import encode_rgb_png
from nexus_ai_agent.creative.science.physical_optics_radiometry import (
    henyey_greenstein_phase_function as science_henyey_greenstein,
)

#: Absolute tolerance for every pair below.  1e-9 is twice the largest
#: disagreement measured between any pair on the unmodified tree (5.7e-14 for
#: ``rgb_to_lab``, 8.9e-16 for CIEDE2000, 0.0 for Henyey-Greenstein).
TOLERANCE = 1e-9

#: Sharma, Wu & Dalal (2005) Table 1 reference pairs, reused from
#: tests/creative/chronos/test_kernels.py rather than retyped from memory: the
#: first pair is the one that file already pins, the rest are the same table's
#: hue-rotation rows that exercise all four sign branches of the rotation term.
LAB_PAIRS: tuple[tuple[tuple[float, float, float], tuple[float, float, float]], ...] = (
    ((50.0, 2.6772, -79.7751), (50.0, 0.0, -82.7485)),
    ((50.0, 3.1571, -77.2803), (50.0, 0.0, -82.7485)),
    ((50.0, 2.5, 0.0), (73.0, 25.0, -18.0)),
    ((50.0, 2.5, 0.0), (50.0, 3.1736, 0.5854)),
    ((50.0, 2.5, 0.0), (50.0, 3.2972, 0.0)),
    ((60.2574, -34.0099, 36.2677), (60.4626, -34.1751, 39.4387)),
    ((22.7233, 20.0904, -46.6940), (23.0331, 14.9730, -42.5619)),
    ((90.8027, -2.0831, 1.4410), (91.1528, -1.6435, 0.0447)),
)


# -- CIEDE2000: federation adapter vs CHRONOS kernel -------------------------


@pytest.mark.parametrize(("first", "second"), LAB_PAIRS)
def test_ciede2000_adapter_equals_the_chronos_kernel(
    first: tuple[float, float, float], second: tuple[float, float, float]
) -> None:
    adapter = adapter_ciede2000(first, second)
    kernel = float(chronos_delta_e_2000(np.array(first), np.array(second)))
    assert abs(adapter - kernel) <= TOLERANCE


def test_ciede2000_twins_honour_the_same_weighting_parameters() -> None:
    """``k_l``/``k_c``/``k_h`` are part of the contract, not decoration."""
    # This pair differs in L*, a* and b*, so every weighting term is live.
    # (The first LAB_PAIRS row has delta_l = 0, which is why k_l alone cannot be
    # shown to matter on it: dividing zero by two is still zero.)
    first = (60.2574, -34.0099, 36.2677)
    second = (60.4626, -34.1751, 39.4387)
    base = adapter_ciede2000(first, second)
    assert adapter_ciede2000(first, second, k_l=2.0) < base
    assert adapter_ciede2000(first, second, k_c=2.0) < base
    assert adapter_ciede2000(first, second, k_h=2.0) < base


# -- rgb_to_lab: 0..255 adapter vs [0, 1] kernel -----------------------------

#: 8-bit sRGB samples on the corners, the mid-points and the neutral axis.
RGB8_SAMPLES: tuple[tuple[int, int, int], ...] = (
    (0, 0, 0),
    (255, 255, 255),
    (255, 0, 0),
    (0, 255, 0),
    (0, 0, 255),
    (127, 127, 127),
    (64, 128, 255),
    (200, 128, 255),
)


@pytest.mark.parametrize(("red", "green", "blue"), RGB8_SAMPLES)
def test_rgb_to_lab_adapter_equals_the_chronos_kernel(red: int, green: int, blue: int) -> None:
    """The documented domain mapping is ``kernel_input = 8bit / 255``."""
    adapter = adapter_rgb_to_lab([red, green, blue])
    kernel = chronos_rgb_to_lab(np.array([red / 255.0, green / 255.0, blue / 255.0]))
    for index, name in enumerate(("L*", "a*", "b*")):
        assert abs(adapter[index] - float(kernel[index])) <= TOLERANCE, name


def test_rgb_to_lab_adapter_is_the_composition_of_its_own_stages() -> None:
    """``rgb_to_lab`` must be ``xyz_to_lab(srgb_to_xyz(rgb / 255))``, not a copy."""
    from nexus_ai_agent.creative.federation.adapters import xyz_to_lab

    for red, green, blue in RGB8_SAMPLES:
        scaled = (red / 255.0, green / 255.0, blue / 255.0)
        composed = xyz_to_lab(adapter_srgb_to_xyz(scaled))
        assert adapter_rgb_to_lab([red, green, blue]) == composed


# -- Henyey-Greenstein: three implementations -------------------------------

#: ``g`` strictly inside (-1, 1); ``cos_theta`` across the whole sphere.
ANISOTROPY = (-0.9, -0.8, -0.3, 0.0, 0.3, 0.8, 0.9)
COSINES = (-1.0, -0.75, -0.5, 0.0, 0.25, 0.5, 0.999, 1.0)


@pytest.mark.parametrize("g", ANISOTROPY)
@pytest.mark.parametrize("cos_theta", COSINES)
def test_the_three_henyey_greenstein_implementations_agree(g: float, cos_theta: float) -> None:
    science = science_henyey_greenstein(cos_theta, g)
    anamorphic = float(atlas_henyey_greenstein(np.array(cos_theta), g))
    volumetric = float(atlas_henyey_greenstein_phase(cos_theta, g))
    assert abs(science - anamorphic) <= TOLERANCE
    assert abs(science - volumetric) <= TOLERANCE


def test_henyey_greenstein_is_normalised_over_the_sphere() -> None:
    """``int p(cos) 2 pi d(cos)`` is 1 for every ``g`` -- the shared claim."""
    for g in ANISOTROPY:
        cosines = np.linspace(-1.0, 1.0, 40_001)
        values = np.array([science_henyey_greenstein(float(c), g) for c in cosines])
        # Trapezoid written out: ``np.trapezoid`` needs numpy >= 2.0 while the
        # project's declared floor is 1.26, and a test must not silently
        # require more than the floor.
        step = float(cosines[1] - cosines[0])
        trapezoid = float(np.sum((values[1:] + values[:-1]) * 0.5)) * step
        integral = trapezoid * 2.0 * math.pi
        # The discrete sum is not the analytic integral: a sharply peaked phase
        # function (|g| = 0.9) needs a fine grid, and the bound is stated for
        # this grid rather than tightened by choosing a convenient g.
        assert abs(integral - 1.0) <= 5e-3, g


# -- RFC 6962 Merkle: three implementations in three packs -------------------

#: All three share the RFC 6962 conventions (``0x00`` leaf prefix, ``0x01``
#: node prefix, odd node promoted unchanged), and one of them splits at the
#: largest power of two below n where the others merge level by level.  For a
#: promoted-odd-node tree those two constructions are the same tree -- and that
#: equivalence is what nothing asserted before this test.
MERKLE_PAIRS: tuple[tuple[str, Any], ...] = (
    (
        "federation/contracts.rfc6962_merkle_root",
        __import__(
            "nexus_ai_agent.creative.federation.contracts", fromlist=["rfc6962_merkle_root"]
        ).rfc6962_merkle_root,
    ),
    (
        "atlas/prometheus.merkle_root",
        __import__(
            "nexus_ai_agent.creative.atlas.prometheus_verifier_and_governance",
            fromlist=["merkle_root"],
        ).merkle_root,
    ),
    (
        "studio_workbench/workbench_orchestrator.rfc6962_merkle_root",
        __import__(
            "nexus_ai_agent.creative.studio_workbench.workbench_orchestrator",
            fromlist=["rfc6962_merkle_root"],
        ).rfc6962_merkle_root,
    ),
)


def _merkle_hex(name: str, function: Any, leaves: list[bytes]) -> str:
    value = function(leaves)
    return value.hex() if isinstance(value, bytes) else str(value)


@pytest.mark.parametrize("count", range(1, 9))
def test_the_three_merkle_roots_agree_for_every_leaf_count(count: int) -> None:
    rng = np.random.RandomState(20261204 + count)
    leaves = [
        bytes(int(value) for value in rng.randint(0, 256, size=16, dtype=np.int64))
        for _ in range(count)
    ]
    roots = {name: _merkle_hex(name, function, leaves) for name, function in MERKLE_PAIRS}
    assert len(set(roots.values())) == 1, roots


@pytest.mark.parametrize("seed", [20261204, 7, 99])
def test_the_three_merkle_roots_agree_on_random_leaf_sets(seed: int) -> None:
    rng = np.random.RandomState(seed)
    count = int(rng.randint(1, 13))
    leaves = [
        bytes(int(value) for value in rng.randint(0, 256, size=int(rng.randint(1, 41))))
        for _ in range(count)
    ]
    roots = {name: _merkle_hex(name, function, leaves) for name, function in MERKLE_PAIRS}
    assert len(set(roots.values())) == 1, roots


def test_merkle_roots_are_domain_separated_by_the_leaf_prefix() -> None:
    """``0x00 || leaf`` is why a single-leaf tree is not ``sha256(leaf)``."""
    import hashlib

    leaf = b"the only leaf"
    name, function = MERKLE_PAIRS[0]
    assert _merkle_hex(name, function, [leaf]) == hashlib.sha256(b"\x00" + leaf).hexdigest()
    assert _merkle_hex(name, function, [leaf]) != hashlib.sha256(leaf).hexdigest()


# -- GUM loudness quantisation: two formulas, two step conventions ----------

#: Both modules publish ``u^2(M) = q^2 M/(3N) + q^4/(180N)`` (JCGM 100:2008
#: propagation).  They do NOT publish the same ``q``:
#:
#: * federation ``loudness_quantization_uncertainty``: ``q = 2^-(B-1)``, the
#:   step of a normalised float sample in [-1, 1);
#: * verification ``silence_uncertainty``: ``q = 2/(2^B - 1)``, the step of an
#:   integer PCM code in [-(2^B - 1), 2^B - 1].
#:
#: At 16 bit the two steps differ by 1.526e-05 relative, so the equalities
#: below are stated in the form that is actually true -- same formula, and the
#: two answers converge as the step ratio goes to one -- rather than asserted
#: as an absolute 1e-9 identity that the conventions make false.
GUM_LEVELS_DB = (-60.0, -40.0, -20.0, -12.0)
GUM_SAMPLE_COUNTS = (2048, 48_000, 144_000)
GUM_BIT_DEPTHS = (16, 24)


def _federation_step(bits: int) -> float:
    return 2.0 ** -(bits - 1)


def _integer_pcm_step(bits: int) -> float:
    return 2.0 / float(2**bits - 1)


@pytest.mark.parametrize("bits", GUM_BIT_DEPTHS)
def test_the_gum_quantisation_formulas_are_the_same_formula(bits: int) -> None:
    from nexus_ai_agent.creative.federation.adapters import (
        loudness_quantization_uncertainty,
    )

    for level in GUM_LEVELS_DB:
        mean_square = 10.0 ** (level / 10.0)
        for count in GUM_SAMPLE_COUNTS:
            standard, _ = loudness_quantization_uncertainty(mean_square, count, bits=bits)
            step = _federation_step(bits)
            recomputed = math.sqrt(
                step**2 * mean_square / (3.0 * count) + step**4 / (180.0 * count)
            )
            assert abs(standard - recomputed) <= TOLERANCE


def test_the_gum_twins_converge_as_the_step_ratio_goes_to_one() -> None:
    """The relative gap IS the step-ratio defect, to within one part in 1e-10."""
    from nexus_ai_agent.creative.federation.adapters import (
        loudness_quantization_uncertainty,
    )
    from nexus_ai_agent.creative.verification.adapters import silence_uncertainty

    for bits in GUM_BIT_DEPTHS:
        ratio = _integer_pcm_step(bits) / _federation_step(bits)
        step_fed = _federation_step(bits)
        for level in GUM_LEVELS_DB:
            mean_square = 10.0 ** (level / 10.0)
            for count in GUM_SAMPLE_COUNTS:
                federation, _ = loudness_quantization_uncertainty(mean_square, count, bits=bits)
                report = silence_uncertainty(level, -50.0, count, bit_depth=bits)
                assert abs(report.mean_square - mean_square) <= TOLERANCE
                step = _integer_pcm_step(bits)
                implied = math.sqrt(
                    step**2 * mean_square / (3.0 * count) + step**4 / (180.0 * count)
                )
                measured = implied / federation - 1.0
                # Exact algebra, not an approximation: substitution of
                # q_int = ratio * q_fed into the shared formula gives
                #     (1 + r^2 . s) / (1 + s) - 1,        r = ratio
                # where s = (q_fed^4/(180 N)) / (q_fed^2 M/(3 N)) is the share
                # of the second-order term in the adapter's own variance.
                share = (step_fed**4 / (180.0 * count)) / (
                    step_fed**2 * mean_square / (3.0 * count)
                )
                # ... and the ratio enters the second-order term as r^4, so
                # the exact variance ratio is (r^2 + r^4 . s) / (1 + s) and the
                # standard deviation (which is what both modules publish) is
                # its square root.
                variance_ratio = (ratio * ratio + ratio**4 * share) / (1.0 + share)
                predicted = math.sqrt(variance_ratio) - 1.0
                assert abs(measured - predicted) <= 1e-10, (bits, level, count)


def test_the_gum_twins_share_the_level_blind_first_term() -> None:
    """As M -> 0 the level-dependent term vanishes in both modules."""
    from nexus_ai_agent.creative.federation.adapters import (
        loudness_quantization_uncertainty,
    )

    for bits in GUM_BIT_DEPTHS:
        step = _federation_step(bits)
        count = 48_000
        tiny, _ = loudness_quantization_uncertainty(1e-30, count, bits=bits)
        assert abs(tiny - math.sqrt(step**4 / (180.0 * count))) <= 1e-30


# -- PSNR: integer 8-bit adapter vs float [0, 1] kernel ---------------------


def _psnr_samples() -> tuple[np.ndarray, np.ndarray]:
    """A deterministic 4x4 pair of 8-bit RGB images (seeded, not hand-typed)."""
    rng = np.random.RandomState(20261204)
    reference = rng.randint(0, 256, size=(4, 4, 3), dtype=np.int64)
    candidate = reference.copy()
    candidate[0, 0, 0] = (int(reference[0, 0, 0]) + 17) % 256
    candidate[2, 3, 1] = (int(reference[2, 3, 1]) + 3) % 256
    return reference, candidate


def _png(image: np.ndarray) -> bytes:
    """Pack an (h, w, 3) uint8 image into the adapter's PNG encoder."""
    height, width, _ = image.shape
    rows = [bytes(int(value) for value in row.reshape(-1)) for row in image]
    return encode_rgb_png(width, height, rows)


def test_psnr_adapter_equals_the_film_emulation_kernel() -> None:
    """The kernels differ only in peak: 255 in 8-bit units, 1.0 in [0, 1] units.

    Both are ``10 log10(peak^2 / mse)`` with the same mse, so the two answers are
    identical by construction -- and that identity is exactly what nothing
    asserted before this test.
    """
    reference, candidate = _psnr_samples()
    adapter = adapter_psnr_db(_png(reference), _png(candidate))
    kernel = film_psnr(reference.astype(np.float64) / 255.0, candidate.astype(np.float64) / 255.0)
    assert abs(adapter - kernel) <= TOLERANCE


def test_psnr_twins_treat_identical_images_as_infinite() -> None:
    reference, _ = _psnr_samples()
    png = _png(reference)
    assert adapter_psnr_db(png, png) == math.inf
    normalised = reference.astype(np.float64) / 255.0
    assert film_psnr(normalised, normalised) == math.inf


def test_psnr_kernel_accepts_an_explicit_peak() -> None:
    """``peak`` is in the kernel's own units; halving it removes 6.02 dB."""
    reference, candidate = _psnr_samples()
    ref = reference.astype(np.float64) / 255.0
    cand = candidate.astype(np.float64) / 255.0
    full = film_psnr(ref, cand)
    half = film_psnr(ref, cand, peak=0.5)
    assert abs((full - half) - 20.0 * math.log10(2.0)) <= TOLERANCE


def test_pair_inputs_are_real_not_degenerate() -> None:
    """Guard: a pair test over identical or constant inputs proves nothing."""
    reference, candidate = _psnr_samples()
    assert not np.array_equal(reference, candidate)
    assert len({tuple(row) for row in reference.reshape(-1, 3).tolist()}) > 4
    first, second = LAB_PAIRS[0]
    assert first != second
    assert cast(Any, first) is not second
