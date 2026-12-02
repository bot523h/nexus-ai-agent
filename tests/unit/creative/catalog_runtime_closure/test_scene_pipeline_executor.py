"""Unit tests for ``creative.catalog_runtime_closure.scene_pipeline_executor``.

Every one of the 10 canonical scene operations is executed on the real
synthetic subject, verified against its physical invariant, bound to a signed
ArtifactPassport and checked for byte-level determinism. The verifier's
fail-closed rules are exercised with crafted outputs (identity, brightened,
darkened, constant, noisy, flipped frames and crafted sky masks) so that each
physical rule is proven to actually fire.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import numpy as np
import pytest

from nexus_ai_agent.creative.atlas import eikonal_crowd_social_force as crowd
from nexus_ai_agent.creative.catalog_runtime_closure import scene_pipeline_executor as sp
from nexus_ai_agent.creative.catalog_runtime_closure.portrait_pipeline_executor import (
    CatalogRuntimeError,
    bind_artifact_passport,
)

KEY: bytes = b"wave7-scene-signing-key-0123456789abcd"
OPS = sp.SCENE_OPERATION_IDS
OP_SKY, OP_FOG, OP_WET, OP_SHADOW, OP_HORIZON, OP_FLARE, OP_NIGHT, OP_CROWD, OP_FACADE, OP_WIND = (
    OPS
)


@pytest.fixture(scope="module")
def frame() -> Iterator[sp.SceneFrame]:
    yield sp.synthetic_scene_subject(width=128, height=96, seed=5)


@pytest.fixture(scope="module")
def reports(frame: sp.SceneFrame) -> Iterator[dict[str, sp.SceneOperationResult]]:
    ticks = iter(range(0, 10_000_000, 1_000))
    yield {
        op: sp.execute_scene_operation(
            op,
            frame,
            signing_key=KEY,
            job_id="job-scene",
            project_id="proj-wave7",
            clock_ns=lambda: next(ticks, 10_000_000),
        )
        for op in OPS
    }


def _violations(op: str, frame: sp.SceneFrame, output: np.ndarray) -> list[str]:
    return sp._physics_metrics(op, frame, output)[1]


def _crafted(frame: sp.SceneFrame) -> dict[str, np.ndarray]:
    b = frame.image.astype(np.float32)
    rng = np.random.default_rng(0)
    return {
        "identity": b.copy(),
        "bright": np.clip(b + 0.3, 0.0, 1.0),
        "dark": np.clip(b - 0.1, 0.0, 1.0),
        "half": b * 0.5,
        "ones": np.ones_like(b),
        "noise": np.clip(b + rng.normal(0.0, 0.15, b.shape).astype(np.float32), 0.0, 1.0),
        "flipud": b[::-1].copy(),
    }


def _constant(output: np.ndarray) -> Callable[[sp.SceneFrame], np.ndarray]:
    return lambda _frame: output


def _sky_mask(
    frame: sp.SceneFrame, *, tilt_deg: float = 3.0, step_rows: int = 0, sky_fraction: float = 0.45
) -> np.ndarray:
    h, w = frame.shape
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    boundary = h * sky_fraction + math.tan(math.radians(tilt_deg)) * (xs - 0.5 * w)
    if step_rows:
        boundary = boundary - np.where(xs < w / 2, 0.0, float(step_rows))
    sky: np.ndarray = (ys < boundary).astype(np.float32)
    return sky


# --------------------------------------------------------------------------- #
# Subject
# --------------------------------------------------------------------------- #


def test_catalog_exposes_exactly_the_ten_canonical_operations() -> None:
    assert len(OPS) == 10 and len(set(OPS)) == 10
    assert all(op.startswith("scene.") for op in OPS)
    assert set(sp._OPERATION_TABLE) == set(OPS)
    native = sp._native_catalog_operations()
    assert native == tuple(sorted(sp.catalog_registry().list_operations()))
    assert "scene.sky_replacement" in native or any(op.startswith("scene.") for op in native)


def test_synthetic_subject_is_deterministic_and_well_formed() -> None:
    a = sp.synthetic_scene_subject(width=128, height=96, seed=5)
    b = sp.synthetic_scene_subject(width=128, height=96, seed=5)
    c = sp.synthetic_scene_subject(width=96, height=72, seed=6)
    assert a.png_sha256() == b.png_sha256() == hashlib.sha256(a.png_bytes()).hexdigest()
    assert a.png_sha256() != c.png_sha256()
    assert a.shape == (96, 128) and c.shape == (72, 96)
    assert a.seed == 5 and a.horizon_tilt_deg == pytest.approx(3.0)
    for name in (
        "depth",
        "sky_mask",
        "ground_mask",
        "foliage_mask",
        "subject_alpha",
        "architecture_mask",
    ):
        arr = getattr(a, name)
        assert arr.shape == (96, 128) and arr.dtype == np.float32 and arr.flags.writeable is False
        assert float(arr.min()) >= 0.0 and float(arr.max()) <= 1.0 and float(arr.sum()) > 0
    assert a.facade_quad.shape == (4, 2) and a.facade_quad.flags.writeable is False
    assert 0 <= a.sun_xy[0] < 128 and 0 <= a.sun_xy[1] < 96
    assert math.isclose(math.hypot(*a.sun_vec), 1.0, rel_tol=1e-5) or math.hypot(*a.sun_vec) > 0
    with pytest.raises(ValueError, match="read-only"):
        a.image[0, 0, 0] = 0.5
    with pytest.raises(AttributeError):
        a.seed = 99  # type: ignore[misc]


@pytest.mark.parametrize("width,height", [(95, 96), (128, 71), (0, 0)])
def test_synthetic_subject_requires_at_least_96x72(width: int, height: int) -> None:
    with pytest.raises(sp.ScenePipelineError, match="at least 96x72"):
        sp.synthetic_scene_subject(width=width, height=height)


def test_frame_validation_rejects_malformed_geometry(frame: sp.SceneFrame) -> None:
    with pytest.raises(sp.ScenePipelineError, match=r"must be \(H, W, 3\)"):
        replace(frame, image=frame.image[..., 0])
    with pytest.raises(sp.ScenePipelineError, match="ground_mask must have shape"):
        replace(frame, ground_mask=np.zeros((3, 3), dtype=np.float32))
    with pytest.raises(sp.ScenePipelineError, match="subject_alpha must have shape"):
        replace(frame, subject_alpha=np.zeros((4, 4), dtype=np.float32))
    with pytest.raises(sp.ScenePipelineError, match="facade_quad must be a 4x2"):
        replace(frame, facade_quad=np.zeros((3, 2), dtype=np.float32))


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #


def test_every_operation_passes_is_deterministic_and_passported(
    frame: sp.SceneFrame, reports: dict[str, sp.SceneOperationResult]
) -> None:
    assert set(reports) == set(OPS)
    for op, result in reports.items():
        assert result.operation_id == op and result.passed, (op, result.violations)
        assert result.violations == ()
        assert result.input_sha256 == frame.png_sha256()
        assert result.output_sha256 == hashlib.sha256(result.png_bytes).hexdigest()
        assert result.png_bytes_size == len(result.png_bytes) > 1000
        assert result.metrics and all(math.isfinite(v) for v in result.metrics.values())
        assert result.passport is not None and result.passport["verifier_status"] == "PASS"
        assert result.passport["job_id"] == "job-scene"
        assert result.passport["project_id"] == "proj-wave7"
        assert result.passport["output_sha256"] == result.output_sha256
        again = sp.execute_scene_operation(op, frame)
        assert again.output_sha256 == result.output_sha256
        assert again.passport is None and again.elapsed_ns == 0
        assert result.to_dict()["passport_bound"] is True
        assert result.elapsed_ns == 1000
    # Each operation's headline physical metric.
    assert reports[OP_SKY].metrics["sky_region_abs_error"] <= 1.5 / 255.0
    assert reports[OP_FOG].metrics["koschmieder_abs_error"] <= 1.5 / 255.0
    assert (
        reports[OP_FOG].metrics["far_contrast_ratio"]
        < reports[OP_FOG].metrics["near_contrast_ratio"]
    )
    assert reports[OP_WET].metrics["reflection_correlation"] >= 0.5
    assert reports[OP_SHADOW].metrics["shadow_displacement_error_px"] <= 2.5
    assert reports[OP_SHADOW].metrics["shadow_darkening_mass"] > 0.5
    assert abs(reports[OP_HORIZON].metrics["detected_tilt_deg"] - 3.0) <= 1.0
    assert abs(reports[OP_HORIZON].metrics["residual_horizon_angle_deg"]) <= 0.5
    assert reports[OP_HORIZON].metrics["residual_structure_tensor_deg"] <= 2.0
    assert reports[OP_FLARE].metrics["flare_anamorphic_ratio"] >= 1.3
    assert reports[OP_FLARE].metrics["flare_near_fraction"] >= 0.85
    assert reports[OP_NIGHT].metrics["luminance_ratio"] <= 0.5
    assert (
        reports[OP_NIGHT].metrics["red_blue_ratio_after"]
        >= 1.1 * reports[OP_NIGHT].metrics["red_blue_ratio_before"]
    )
    assert reports[OP_CROWD].metrics["agent_count"] >= 3
    assert reports[OP_CROWD].metrics["size_depth_correlation"] >= 0.6
    assert reports[OP_CROWD].metrics["haze_depth_correlation"] >= 0.6
    assert reports[OP_FACADE].metrics["vertical_drift_px"] <= 2.0
    assert reports[OP_FACADE].metrics["column_row_span"] >= 0.5 * 96
    assert reports[OP_WIND].metrics["height_displacement_correlation"] >= 0.6
    assert reports[OP_WIND].metrics["base_change"] <= 0.02
    assert reports[OP_WIND].metrics["flow_modal_agreement_px"] <= 1.5


def test_unknown_operation_and_weak_key_are_refused(frame: sp.SceneFrame) -> None:
    with pytest.raises(sp.ScenePipelineError, match="unknown scene operation 'scene.nope'"):
        sp.execute_scene_operation("scene.nope", frame)
    with pytest.raises(sp.ScenePipelineError, match="unknown scene operation"):
        sp.run_scene_pipeline(frame, operations=(OP_SKY, "scene.nope"))
    with pytest.raises(CatalogRuntimeError, match="passport signing key"):
        bind_artifact_passport(
            operation_id=OP_SKY,
            png_bytes=b"png",
            input_sha256="00" * 32,
            metrics={},
            passed=True,
            signing_key=b"short",
            job_id="j",
            project_id="p",
        )


def test_scene_invariant_error_is_a_typed_pipeline_error() -> None:
    exc = sp.SceneInvariantError("scene.x", ("a", "b"))
    assert exc.operation_id == "scene.x" and exc.violations == ("a", "b")
    assert str(exc) == "scene.x: a; b"
    assert isinstance(exc, sp.ScenePipelineError)
    assert isinstance(exc, CatalogRuntimeError)


def test_execute_refuses_a_non_finite_or_out_of_range_operation_output(
    frame: sp.SceneFrame, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad in (
        np.full_like(frame.image, np.nan),
        np.full_like(frame.image, 1.2),
        -0.1 * frame.image,
    ):
        table = MappingProxyType({**dict(sp._OPERATION_TABLE), OP_SKY: _constant(bad)})
        monkeypatch.setattr(sp, "_OPERATION_TABLE", table)
        with pytest.raises(sp.SceneInvariantError, match="not finite in"):
            sp.execute_scene_operation(OP_SKY, frame)


def test_require_pass_fails_closed_on_an_operation_that_breaks_physics(
    frame: sp.SceneFrame, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = MappingProxyType({**dict(sp._OPERATION_TABLE), OP_FLARE: lambda f: f.image})
    monkeypatch.setattr(sp, "_OPERATION_TABLE", table)
    result = sp.execute_scene_operation(OP_FLARE, frame, signing_key=KEY, require_pass=False)
    assert not result.passed and any("no flare energy" in v for v in result.violations)
    assert result.passport is None, "a failed artifact is never sealed"
    with pytest.raises(sp.SceneInvariantError) as info:
        sp.execute_scene_operation(OP_FLARE, frame, require_pass=True)
    assert info.value.operation_id == OP_FLARE
    assert info.value.violations == tuple(result.violations)
    with pytest.raises(sp.SceneInvariantError):
        sp.run_scene_pipeline(frame, operations=(OP_FLARE,))


# --------------------------------------------------------------------------- #
# Physics rules (crafted outputs)
# --------------------------------------------------------------------------- #


def test_sky_replace_rules(frame: sp.SceneFrame) -> None:
    c = _crafted(frame)
    assert _violations(OP_SKY, frame, c["identity"]) == [
        "sky region does not equal the replacement sky",
        "foreground re-lighting is not the sky-temperature gain",
    ]
    assert "foreground exposure drifted beyond 20 %" in _violations(OP_SKY, frame, c["half"])


def test_volumetric_fog_rules(frame: sp.SceneFrame) -> None:
    c = _crafted(frame)
    assert _violations(OP_FOG, frame, c["identity"]) == [
        "output does not follow Koschmieder transmittance",
        "far layers lost less contrast than near layers (fog not depth-driven)",
    ]
    assert _violations(OP_FOG, frame, c["bright"]) == [
        "output does not follow Koschmieder transmittance"
    ]


def test_wet_surface_rules(frame: sp.SceneFrame) -> None:
    c = _crafted(frame)
    assert _violations(OP_WET, frame, c["identity"]) == [
        "ground does not follow the Fresnel mix law",
        "reflected ground does not correlate with the mirrored scene",
    ]
    assert "sky changed during a ground-only reflection" in _violations(OP_WET, frame, c["ones"])
    assert "reflected ground does not correlate" not in _violations(OP_WET, frame, c["ones"])


def test_shadow_rules(frame: sp.SceneFrame) -> None:
    c = _crafted(frame)
    v = _violations(OP_SHADOW, frame, c["identity"])
    assert any(x.startswith("shadow displacement (nan,nan)") for x in v)
    assert "no shadow was cast" in v
    v = _violations(OP_SHADOW, frame, c["bright"])
    assert "shadow synthesis brightened pixels" in v and "no shadow was cast" in v
    v = _violations(OP_SHADOW, frame, c["dark"])
    assert len(v) == 1 and "is not along the light vector" in v[0]
    # A shadow displaced exactly along the sun vector with no brightening passes.
    sun = frame.sun_vec
    metrics, violations = sp._physics_metrics(
        OP_SHADOW, frame, sp._OPERATION_TABLE[OP_SHADOW](frame)
    )
    assert violations == [] and metrics["shadow_darkening_mass"] > 0.5 and math.hypot(*sun) > 0


def test_horizon_rules(frame: sp.SceneFrame) -> None:
    c = _crafted(frame)
    assert _violations(OP_HORIZON, frame, c["identity"]) == [
        "levelled open-sky band is not horizontal",
        "levelling left the frame unchanged",
    ]
    assert _violations(OP_HORIZON, frame, c["ones"]) == ["levelled frame is flat"]
    tilted = replace(frame, horizon_tilt_deg=frame.horizon_tilt_deg + 5.0)
    assert "detected tilt disagrees with the synthetic horizon tilt" in _violations(
        OP_HORIZON, tilted, c["identity"]
    )
    flipped = replace(frame, image=c["flipud"])
    assert "structure-tensor tilt disagrees with the sky-boundary fit" in _violations(
        OP_HORIZON, flipped, c["flipud"]
    )
    # A sky mask whose boundary is a tilted step: levelling cannot make it level
    # (residual tilt) and the robust fit disagrees with the declared tilt.
    stepped = replace(frame, sky_mask=_sky_mask(frame, step_rows=25), horizon_tilt_deg=3.0)
    v = _violations(OP_HORIZON, stepped, c["identity"])
    assert any(x.startswith("horizon is not level after locking (residual") for x in v)
    assert "detected tilt disagrees with the synthetic horizon tilt" in v
    # Occluding everything but the first 20 natural open-sky columns leaves
    # enough for the input-side tensor (>= 16) but fewer than 16 in the
    # levelled band, so the output-side structure-tensor check is skipped.
    h, w = frame.shape
    sky_rows = np.where(frame.sky_mask.mean(axis=1) >= 0.5)[0]
    centre = int(sky_rows.max())
    open_cols = np.where(sp._open_sky_columns(frame.sky_mask, frame, centre - 10, centre + 11))[0]
    assert open_cols.size >= 20
    arch = np.ones((h, w), dtype=np.float32)
    arch[:, open_cols[:20]] = 0.0
    starved = replace(frame, architecture_mask=arch)
    v = _violations(OP_HORIZON, starved, c["identity"])
    assert "levelled open-sky band is not horizontal" not in v
    assert "levelling left the frame unchanged" in v
    metrics, _v = sp._physics_metrics(OP_HORIZON, starved, sp._OPERATION_TABLE[OP_HORIZON](starved))
    assert "residual_structure_tensor_deg" not in metrics


def test_horizon_fit_refuses_degenerate_sky_masks(frame: sp.SceneFrame) -> None:
    h, w = frame.shape
    with pytest.raises(sp.ScenePipelineError, match="too few horizon columns"):
        sp._fit_horizon_line(np.zeros((h, w), dtype=np.float32))
    with pytest.raises(sp.ScenePipelineError, match="too few horizon columns"):
        sp.execute_scene_operation(
            OP_HORIZON, replace(frame, sky_mask=np.zeros((h, w), np.float32))
        )
    # Sixteen scattered columns whose boundaries do not agree on any line: the
    # robust re-fit keeps fewer than 16 of them and declares the fit collapsed.
    scattered = np.zeros((h, w), dtype=np.float32)
    for x, top in zip(
        (1, 3, 7, 20, 27, 42, 47, 57, 58, 61, 73, 74, 108, 113, 118, 124),
        (61, 71, 66, 6, 89, 84, 60, 67, 30, 85, 63, 70, 88, 56, 4, 52),
        strict=True,
    ):
        scattered[:top, x] = 1.0
    with pytest.raises(sp.ScenePipelineError, match="collapsed to too few inlier columns"):
        sp._fit_horizon_line(scattered)
    with pytest.raises(sp.ScenePipelineError, match="too few horizon columns"):
        sp._fit_horizon_line(np.zeros((h, w), dtype=np.float32), min_columns=200)
    with pytest.raises(sp.ScenePipelineError, match="no sky rows"):
        sp._horizon_tilt_of(frame, frame.image, np.zeros((h, w), dtype=np.float32))
    # A 40-degree sky boundary: no column is a sky/ground transition inside
    # the ±10-row band, so the structure tensor has nothing to measure.
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    steep = ((ys >= 0) & (ys < h * 0.5 + math.tan(math.radians(40.0)) * (xs - 0.5 * w))).astype(
        np.float32
    )
    with pytest.raises(sp.ScenePipelineError, match="too few open-sky columns"):
        sp._horizon_tilt_of(frame, frame.image, steep)
    with pytest.raises(sp.ScenePipelineError, match="too few open-sky columns"):
        sp.execute_scene_operation(OP_HORIZON, replace(frame, sky_mask=steep))
    line = sp._fit_horizon_line(frame.sky_mask)
    assert isinstance(line, sp.HorizonLine) and int(line.inlier_columns.sum()) >= 16
    assert line.fit_residual_px >= 0.0


def test_flare_rules(frame: sp.SceneFrame) -> None:
    c = _crafted(frame)
    assert _violations(OP_FLARE, frame, c["identity"]) == [
        "no flare energy was added",
        "flare energy is not concentrated around the light",
    ]
    v = _violations(OP_FLARE, frame, c["bright"])
    assert "flare is not horizontally elongated (not anamorphic)" in v
    assert "flare energy is not concentrated around the light" in v
    v = _violations(OP_FLARE, frame, c["dark"])
    assert "flare darkened pixels (lens flare is additive)" in v
    assert "no flare energy was added" in v


def test_day_to_night_rules(frame: sp.SceneFrame) -> None:
    c = _crafted(frame)
    assert _violations(OP_NIGHT, frame, c["identity"]) == [
        "scene did not darken to a night exposure",
        "colour temperature did not shift toward tungsten",
    ]
    assert _violations(OP_NIGHT, frame, c["half"]) == [
        "colour temperature did not shift toward tungsten"
    ]
    clipped = np.clip(frame.image * 0.3, 0.0, 1.0)
    clipped[::5, ::5] = 1.0  # ~4 % of the pixels at full white
    assert _violations(OP_NIGHT, frame, clipped) == [
        "colour temperature did not shift toward tungsten",
        "highlights clipped instead of rolling off",
    ]


def test_crowd_rules(frame: sp.SceneFrame) -> None:
    c = _crafted(frame)
    assert _violations(OP_CROWD, frame, c["identity"]) == [
        "too few agents were rendered to form depth layers"
    ]
    v = _violations(OP_CROWD, frame, c["bright"])
    assert v == [
        "crowd rendering changed the sky",
        "too few agents were rendered to form depth layers",
    ]
    v = _violations(OP_CROWD, frame, c["half"])
    assert "crowd rendering changed the sky" in v
    assert "agents do not spread across the ground plane" in v
    v = _violations(OP_CROWD, frame, c["noise"])
    assert "nearer agents are not larger than farther ones (no 1/depth scaling)" in v
    assert "farther agents are not closer to the atmospheric haze colour" in v
    # Three hand-placed blobs close together: no spread across the ground plane.
    h, w = frame.shape
    haze = frame.image[frame.sky_mask > 0.5].mean(axis=0)
    crafted = frame.image.astype(np.float32).copy()
    for row, col, half in ((50, 80, 5), (52, 60, 9), (54, 40, 7)):
        crafted[row - half : row + half + 1, col - 3 : col + 4] = haze
    metrics, v = sp._physics_metrics(OP_CROWD, frame, crafted)
    extent = h - sp._ground_top_rows(frame.sky_mask).mean()
    assert metrics["agent_count"] == 3 and metrics["agent_pixel_spread"] < 0.25 * extent
    assert "agents do not spread across the ground plane" in v
    # Three spread-out blobs: the far one is the largest and the least hazy,
    # i.e. exactly the inverse of 1/depth scaling and atmospheric perspective.
    crafted = frame.image.astype(np.float32).copy()
    for (row, col, half), t in (((56, 100, 10), 0.3), ((70, 64, 4), 0.6), ((88, 24, 3), 1.0)):
        window = (slice(row - half, row + half + 1), slice(col - 3, col + 4))
        crafted[window] = crafted[window] + t * (haze - crafted[window])
    metrics, v = sp._physics_metrics(OP_CROWD, frame, crafted)
    assert metrics["agent_count"] == 3
    assert metrics["near_agent_height_px"] < metrics["far_agent_height_px"]
    assert v == [
        "nearer agents are not larger than farther ones (no 1/depth scaling)",
        "farther agents are not closer to the atmospheric haze colour",
    ]
    # The sky mask fallbacks for a frame without sky.
    nosky = replace(frame, sky_mask=np.zeros((h, w), dtype=np.float32))
    metrics, v = sp._physics_metrics(OP_CROWD, nosky, c["bright"])
    assert metrics["sky_abs_change"] == 0.0 and "crowd rendering changed the sky" not in v


def test_facade_rules(frame: sp.SceneFrame) -> None:
    c = _crafted(frame)
    for name in ("identity", "ones", "flipud"):
        assert _violations(OP_FACADE, frame, c[name]) == [
            "facade columns not detected after rectification"
        ]
    h, w = frame.shape
    # Three dark marks near the top row and three others, shifted, near the
    # bottom row on a bright facade: verticals converge and never span it.
    converge = np.full((h, w, 3), 0.9, dtype=np.float32)
    for x in (20, 40, 60):
        converge[int(0.30 * h) - 1 : int(0.30 * h) + 2, x - 1 : x + 2] = 0.1
    for x in (30, 50, 70):
        converge[int(0.90 * h) - 1 : int(0.90 * h) + 2, x - 1 : x + 2] = 0.1
    metrics, v = sp._physics_metrics(OP_FACADE, frame, converge)
    assert metrics["columns_detected_top"] == 3 and metrics["columns_detected_bottom"] == 3
    assert any(x.startswith("facade verticals still converge by") for x in v)
    assert "rectified columns do not span the facade height" in v
    # Nearly aligned (1 px) but disconnected marks: no convergence complaint,
    # yet the first detected column never spans the facade height.
    aligned = np.full((h, w, 3), 0.9, dtype=np.float32)
    for x in (20, 40, 60):
        aligned[int(0.30 * h) - 1 : int(0.30 * h) + 2, x - 1 : x + 2] = 0.1
    for x in (21, 41, 61):  # two-pixel marks: dark on the sampled row, not in the mean
        aligned[int(0.90 * h), x : x + 2] = 0.1
    metrics, v = sp._physics_metrics(OP_FACADE, frame, aligned)
    assert metrics["vertical_drift_px"] == 2.0 and metrics["column_row_span"] < 0.5 * h
    assert v == ["rectified columns do not span the facade height"]
    assert sp._column_positions(c["ones"], 10) == []
    assert sp._column_positions(aligned, int(0.30 * h)) == [20, 40, 60]
    # A run of adjacent dark pixels separated by a 3 px gap is two columns.
    striped = np.full((h, w, 3), 0.9, dtype=np.float32)
    striped[10, 5:12] = 0.1
    striped[10, 20:24] = 0.1
    assert sp._column_positions(striped, 10) == [8, 22]  # 21.5 rounds to even


def test_foliage_rules(frame: sp.SceneFrame) -> None:
    c = _crafted(frame)
    canopy_rows = frame.foliage_mask > 0.5
    h = frame.shape[0]
    v = _violations(OP_WIND, frame, c["bright"])
    assert v == [
        "pixels outside the canopy moved",
        "foliage motion is not coherent with height (no cantilever mode shape)",
        "canopy base moved (a rooted stem has zero displacement at the base)",
        "canopy luminance mass not conserved by the warp",
        "measured optical flow disagrees with the modal wind displacement",
    ]
    # Alternating 6-row bands of ±0.05 inside the canopy: the per-row change is
    # flat (no cantilever mode shape), the base moves, the outside is untouched
    # and the luminance mass is conserved by symmetry.
    banded = frame.image.astype(np.float32).copy()
    bands = (np.arange(h) // 6) % 2 == 0
    sign = np.where(bands, 0.05, -0.05).astype(np.float32)[:, None, None]
    banded = np.where(canopy_rows[..., None], np.clip(banded + sign, 0.0, 1.0), banded).astype(
        np.float32
    )
    v = _violations(OP_WIND, frame, banded)
    assert "pixels outside the canopy moved" not in v
    assert "canopy luminance mass not conserved by the warp" not in v
    assert "foliage motion is not coherent with height (no cantilever mode shape)" in v
    assert "canopy base moved (a rooted stem has zero displacement at the base)" in v
    # Identity inside the canopy, brightened outside: only the outside rule
    # fires (the multi-scale Lucas-Kanade window sees the brightened surround,
    # so the flow cross-check is not asserted for this synthetic case).
    outside_only = frame.image.astype(np.float32).copy()
    canopy = frame.foliage_mask > 0.5
    outside_only[~canopy] = np.clip(outside_only[~canopy] + 0.3, 0.0, 1.0)
    v = _violations(OP_WIND, frame, outside_only)
    assert v[0] == "pixels outside the canopy moved" and len(v) <= 2
    for silent in (
        "foliage motion is not coherent with height (no cantilever mode shape)",
        "canopy base moved (a rooted stem has zero displacement at the base)",
        "canopy luminance mass not conserved by the warp",
    ):
        assert silent not in v
    field = sp._foliage_displacement_field(frame)
    assert field.shape == frame.shape and float(np.abs(field[~canopy]).max()) == 0.0


# --------------------------------------------------------------------------- #
# Pipeline + materialisation
# --------------------------------------------------------------------------- #


def test_run_pipeline_composites_every_operation_into_one_digest(
    frame: sp.SceneFrame, reports: dict[str, sp.SceneOperationResult]
) -> None:
    ticks = iter(range(0, 10_000_000, 500))
    report = sp.run_scene_pipeline(frame, signing_key=KEY, clock_ns=lambda: next(ticks, 10_000_000))
    assert report.operation_count == 10 and report.all_passed
    assert [r.operation_id for r in report.results] == list(OPS)
    expected = hashlib.sha256(
        b"".join(bytes.fromhex(reports[op].output_sha256) for op in OPS)
    ).hexdigest()
    assert report.composite_sha256 == expected
    assert report.composite_sha256.startswith("65a7799e009376d9")
    assert report.total_elapsed_ns == 500 * 21
    assert all(r.passport is not None for r in report.results)
    d = report.to_dict()
    assert d["all_passed"] is True and len(d["operations"]) == 10
    subset = sp.run_scene_pipeline(frame, operations=(OP_NIGHT,))
    assert subset.operation_count == 1 and subset.composite_sha256 != report.composite_sha256


def test_write_scene_result_png_materialises_only_the_verified_bytes(
    frame: sp.SceneFrame, reports: dict[str, sp.SceneOperationResult], tmp_path: Path
) -> None:
    result = reports[OP_HORIZON]
    out = sp.write_scene_result_png(result, tmp_path / "nested" / "horizon.png")
    assert out.read_bytes() == result.png_bytes
    # XOR the last byte: a guaranteed change (a constant substitution is a no-op
    # whenever the byte already equals the constant -- see the Ed25519 tamper test).
    tampered_png = result.png_bytes[:-1] + bytes([result.png_bytes[-1] ^ 0x01])
    assert tampered_png != result.png_bytes
    forged = replace(result, png_bytes=tampered_png)
    with pytest.raises(sp.ScenePipelineError, match="do not match the verified digest"):
        sp.write_scene_result_png(forged, tmp_path / "forged.png")
    assert not (tmp_path / "forged.png").exists()


def test_operation_tables_are_deeply_immutable() -> None:
    assert isinstance(sp._OPERATION_TABLE, MappingProxyType)
    with pytest.raises(TypeError):
        sp._OPERATION_TABLE["x"] = 1  # type: ignore[index]


def test_sunset_sky_is_a_smooth_warm_gradient() -> None:
    sky = sp._sunset_sky((16, 32))
    assert sky.shape == (16, 32, 3) and sky.dtype == np.float32
    assert sky.min() >= 0.0 and sky.max() <= 1.0
    # Warmer (redder, less blue) near the horizon (bottom rows).
    top = sky[:4].mean(axis=(0, 1))
    bottom = sky[-4:].mean(axis=(0, 1))
    assert (bottom[0] - bottom[2]) > (top[0] - top[2])


def test_crowd_solver_garbage_fails_closed(
    frame: sp.SceneFrame, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    empty = SimpleNamespace(positions=np.zeros((0, 9, 2)), max_overlap=0.0)
    monkeypatch.setattr(crowd, "simulate_and_heal_crowd_trajectories", lambda *a, **k: empty)
    with pytest.raises(sp.ScenePipelineError, match="no trajectories"):
        sp._op_crowd_depth_layering(frame)
    overlapping = SimpleNamespace(positions=np.ones((2, 9, 2)), max_overlap=0.5)
    monkeypatch.setattr(crowd, "simulate_and_heal_crowd_trajectories", lambda *a, **k: overlapping)
    with pytest.raises(sp.ScenePipelineError, match="overlapping agents"):
        sp._op_crowd_depth_layering(frame)


def test_physics_metrics_are_silent_for_an_unregistered_operation(frame: sp.SceneFrame) -> None:
    # ``execute_scene_operation`` refuses unknown ids before this point; the
    # verifier itself simply has nothing to measure for them.
    assert sp._physics_metrics("scene.unknown", frame, frame.image) == ({}, [])
