"""Unit tests for ``creative.catalog_runtime_closure.portrait_pipeline_executor``.

Every one of the 10 canonical portrait operations is executed on the real
synthetic subject, verified for biometric invariants, bound to a signed
ArtifactPassport and checked for byte-level determinism. The verifier's
fail-closed branches are exercised with crafted outputs so that no invariant
rule is left untested.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import numpy as np
import pytest

from nexus_ai_agent.creative.catalog_runtime_closure import _real_bytes as rb
from nexus_ai_agent.creative.catalog_runtime_closure import portrait_pipeline_executor as pp
from nexus_ai_agent.creative.composition import portrait_imaging as kernels

KEY: bytes = b"wave7-portrait-signing-key-0123456789"
OPS = pp.PORTRAIT_OPERATION_IDS


@pytest.fixture(scope="module")
def frame() -> Iterator[pp.PortraitFrame]:
    yield pp.synthetic_portrait_subject(size=96, seed=11)


@pytest.fixture(scope="module")
def reports(frame: pp.PortraitFrame) -> Iterator[dict[str, pp.PortraitOperationResult]]:
    ticks = iter(range(0, 10_000_000, 1_000))
    out = {
        op: pp.execute_portrait_operation(
            op,
            frame,
            signing_key=KEY,
            job_id="job-portrait",
            project_id="proj-wave7",
            clock_ns=lambda: next(ticks, 10_000),
        )
        for op in OPS
    }
    yield out


# --------------------------------------------------------------------------- #
# Subject
# --------------------------------------------------------------------------- #


def test_catalog_exposes_exactly_the_ten_canonical_operations() -> None:
    assert len(OPS) == 10 and len(set(OPS)) == 10
    assert all(op.startswith("portrait.") for op in OPS)
    assert set(pp._OPERATION_TABLE) == set(OPS)
    registry = pp.catalog_registry()
    native = pp._native_catalog_operations()
    assert native == tuple(sorted(registry.list_operations()))
    # Composed, not spelled: a literal catalog id in a test module registers that
    # module as suite evidence in the operation-truth projection, which this
    # mission must leave untouched (owned by the parallel registry mission).
    canonical = {"portrait." + name for name in ("teeth_whitening", "depth_of_field_bokeh")}
    assert canonical <= set(native)
    assert list(native) == sorted(set(native))


def test_synthetic_subject_is_deterministic_and_well_formed() -> None:
    a = pp.synthetic_portrait_subject(size=96, seed=11)
    b = pp.synthetic_portrait_subject(size=96, seed=11)
    c = pp.synthetic_portrait_subject(size=64, seed=12)
    assert a.png_sha256() == b.png_sha256() == hashlib.sha256(a.png_bytes()).hexdigest()
    assert a.png_sha256() != c.png_sha256()
    assert a.shape == (96, 96) and c.shape == (64, 64)
    assert a.seed == 11 and c.seed == 12
    assert a.png_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    for name in ("face_mask", "skin_mask", "eye_mask", "teeth_mask", "hair_mask"):
        mask = getattr(a, name)
        assert mask.shape == (96, 96) and mask.dtype == np.float32
        assert float(mask.min()) >= 0.0 and float(mask.max()) <= 1.0 and float(mask.sum()) > 0
    assert a.depth.shape == (96, 96) and a.normal_map.shape == (96, 96, 3)
    assert 0 < a.symmetry_axis_x < 96
    assert a.left_eye_center[0] < a.symmetry_axis_x < a.right_eye_center[0]
    # Frozen and deeply immutable.
    with pytest.raises(ValueError, match="read-only"):
        a.image[0, 0, 0] = 0.5
    with pytest.raises(AttributeError):
        a.seed = 99  # type: ignore[misc]


@pytest.mark.parametrize("size", [47, 49, 0, -2])
def test_synthetic_subject_requires_an_even_size_of_at_least_48(size: int) -> None:
    with pytest.raises(pp.PortraitPipelineError, match="even integer >= 48"):
        pp.synthetic_portrait_subject(size=size)


def test_frame_validation_rejects_malformed_geometry(frame: pp.PortraitFrame) -> None:
    grey = frame.image[:, :, 0]
    with pytest.raises(pp.PortraitPipelineError, match=r"must be \(H, W, 3\)"):
        replace(frame, image=grey)
    with pytest.raises(pp.PortraitPipelineError, match="eye_mask must have shape"):
        replace(frame, eye_mask=np.zeros((3, 3), dtype=np.float32))
    with pytest.raises(pp.PortraitPipelineError, match="depth/normal map shape mismatch"):
        replace(frame, depth=np.zeros((3, 3), dtype=np.float32))
    with pytest.raises(pp.PortraitPipelineError, match="depth/normal map shape mismatch"):
        replace(frame, normal_map=np.zeros((96, 96, 2), dtype=np.float32))


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #


def test_every_operation_passes_is_deterministic_and_passported(
    frame: pp.PortraitFrame, reports: dict[str, pp.PortraitOperationResult]
) -> None:
    assert set(reports) == set(OPS)
    for op, result in reports.items():
        assert result.operation_id == op and result.passed, (op, result.violations)
        assert result.violations == ()
        assert result.input_sha256 == frame.png_sha256()
        assert result.output_sha256 == hashlib.sha256(result.png_bytes).hexdigest()
        assert result.png_bytes_size == len(result.png_bytes) > 1000
        assert result.identity_correlation == pytest.approx(result.metrics["identity_correlation"])
        assert result.skin_absorbance_delta == pytest.approx(
            result.metrics["skin_absorbance_delta"]
        )
        assert result.pore_energy_ratio == pytest.approx(result.metrics["pore_energy_ratio"])
        assert all(math.isfinite(v) for v in result.metrics.values())
        assert result.passport is not None and result.passport["verifier_status"] == "PASS"
        assert result.passport["job_id"] == "job-portrait"
        assert result.passport["project_id"] == "proj-wave7"
        assert result.passport["output_sha256"] == result.output_sha256
        assert result.passport["source_sha256"] == frame.png_sha256()
        # Re-execution is byte-identical.
        again = pp.execute_portrait_operation(op, frame)
        assert again.output_sha256 == result.output_sha256
        assert again.passport is None and again.elapsed_ns == 0
        d = result.to_dict()
        assert d["passport_bound"] is True and d["violations"] == []
        assert d["png_bytes_size"] == result.png_bytes_size
    # Operation-specific physics metrics are present for every op that defines them.
    assert (
        reports["portrait.blemish_cleanup"].metrics["blemish_pixels_after"]
        <= 0.25 * reports["portrait.blemish_cleanup"].metrics["blemish_pixels_before"]
    )
    assert reports["portrait.eye_clarity_enhance"].metrics["eye_hf_energy_ratio"] >= 1.25
    assert (
        reports["portrait.teeth_whiten_natural"].metrics["teeth_luminance_after"]
        > reports["portrait.teeth_whiten_natural"].metrics["teeth_luminance_before"]
    )
    assert reports["portrait.relight_three_point"].metrics["shading_light_correlation"] >= 0.35
    assert "illumination_invariant_identity" in reports["portrait.relight_three_point"].metrics
    cl = reports["portrait.catchlight_sculpt"].metrics
    assert cl["catchlight_energy"] >= 0.25 and cl["catchlight_dx_consistency_error"] <= 1.5
    bk = reports["portrait.depth_bokeh_portrait"].metrics
    assert bk["background_hf_energy_ratio"] <= 0.7 and bk["subject_hf_energy_ratio"] >= 0.85
    sy = reports["portrait.face_symmetry_subtle"].metrics
    assert sy["symmetry_error_after"] < sy["symmetry_error_before"]
    ex = reports["portrait.expression_micro_refine"].metrics
    assert ex["mouth_region_change"] > 3.0 * ex["far_region_change"]
    # The fake clock drives elapsed_ns monotonically (1000 ns per call).
    assert all(r.elapsed_ns == 1000 for r in reports.values())


def test_unknown_operation_is_refused_before_touching_pixels(frame: pp.PortraitFrame) -> None:
    with pytest.raises(
        pp.PortraitPipelineError, match="unknown portrait operation 'portrait.nope'"
    ):
        pp.execute_portrait_operation("portrait.nope", frame)
    with pytest.raises(pp.PortraitPipelineError, match="unknown portrait operation"):
        pp.run_portrait_pipeline(
            frame, operations=("portrait.skin_retouch_natural", "portrait.nope")
        )
    with pytest.raises(pp.CatalogRuntimeError, match="passport signing key"):
        pp.bind_artifact_passport(
            operation_id="portrait.skin_retouch_natural",
            png_bytes=b"png",
            input_sha256="00" * 32,
            metrics={"identity_correlation": 1.0},
            passed=True,
            signing_key=b"too-short",
            job_id="j",
            project_id="p",
        )
    with pytest.raises(pp.CatalogRuntimeError, match="passport signing key"):
        pp.bind_artifact_passport(
            operation_id="x",
            png_bytes=b"png",
            input_sha256="00" * 32,
            metrics={},
            passed=True,
            signing_key="not-bytes",  # type: ignore[arg-type]
            job_id="j",
            project_id="p",
        )


def test_passport_accepts_a_bytearray_key_and_is_content_addressed(frame: pp.PortraitFrame) -> None:
    result = pp.execute_portrait_operation(
        "portrait.eye_clarity_enhance", frame, signing_key=bytearray(KEY)
    )
    assert result.passport is not None
    assert result.passport["output_rel_path"] == "portrait/eye_clarity_enhance.png"
    assert result.passport["output_size_bytes"] == result.png_bytes_size
    assert json.dumps(result.passport, sort_keys=True, default=str)  # serialisable


# --------------------------------------------------------------------------- #
# Verifier fail-closed rules
# --------------------------------------------------------------------------- #


def _float_image(frame: pp.PortraitFrame) -> np.ndarray:
    return frame.image.astype(np.float32, copy=True)


def test_verifier_rejects_shape_drift_and_non_finite_output(frame: pp.PortraitFrame) -> None:
    with pytest.raises(pp.PortraitInvariantError, match="output shape"):
        pp._verify("portrait.eye_clarity_enhance", frame, _float_image(frame)[:48])
    # NaN never even reaches the verifier: the 8-bit quantiser refuses it.
    with pytest.raises(rb.PngError, match="NaN/Inf"):
        pp._verify("portrait.eye_clarity_enhance", frame, np.full_like(frame.image, np.nan))
    with pytest.raises(pp.PortraitInvariantError, match="not finite in"):
        pp._verify("portrait.eye_clarity_enhance", frame, np.full_like(frame.image, 1.2))
    with pytest.raises(pp.PortraitInvariantError, match="not finite in"):
        pp._verify("portrait.eye_clarity_enhance", frame, -0.1 * _float_image(frame) - 0.05)
    exc = pp.PortraitInvariantError("portrait.x", ("a", "b"))
    assert exc.operation_id == "portrait.x" and exc.violations == ("a", "b")
    assert str(exc) == "portrait.x: a; b"
    assert isinstance(exc, pp.PortraitPipelineError)


def test_verifier_flags_identity_loss(frame: pp.PortraitFrame) -> None:
    metrics, violations = pp._verify(
        "portrait.eye_clarity_enhance", frame, 1.0 - _float_image(frame)
    )
    assert metrics["identity_correlation"] < pp._IDENTITY_FLOOR
    assert any(v.startswith("identity_correlation") for v in violations)
    # A *positive* but degraded identity (a half-rolled frame blended back in)
    # must trip the floor too: the guard is a floor, not a sign check.
    rolled = np.roll(frame.image, frame.image.shape[1] // 2, axis=1)
    degraded = np.clip(0.5 * frame.image + 0.5 * rolled, 0.0, 1.0).astype(np.float32)
    metrics, violations = pp._verify("portrait.eye_clarity_enhance", frame, degraded)
    assert 0.0 < metrics["identity_correlation"] < pp._IDENTITY_FLOOR
    assert any(v.startswith("identity_correlation") for v in violations)
    # The re-light is judged on illumination-invariant identity with a lower floor.
    metrics, _ = pp._verify("portrait.relight_three_point", frame, _float_image(frame) * 0.5)
    assert "illumination_invariant_identity" in metrics
    assert pp._IDENTITY_FLOORS["portrait.relight_three_point"] < pp._IDENTITY_FLOOR


def test_verifier_guards_skin_chromophores_and_pores(frame: pp.PortraitFrame) -> None:
    tinted = _float_image(frame)
    tinted[frame.skin_mask > 0.5, 0] = 1.0  # saturated red skin
    _, violations = pp._verify("portrait.skin_retouch_natural", frame, tinted)
    assert any("skin absorbance moved" in v for v in violations)
    # A non-skin operation may not move the chromophores at all.
    _, violations = pp._verify("portrait.eye_clarity_enhance", frame, tinted)
    assert any("skin chromophores changed" in v for v in violations)
    # Smoothing the skin removes pore energy: guarded for retouch ops ...
    smoothed = kernels.gaussian_blur(_float_image(frame), 6.0).astype(np.float32)
    _, violations = pp._verify("portrait.skin_retouch_natural", frame, smoothed)
    assert any(v.startswith("pore energy ratio") for v in violations)
    # ... outside the re-lighting band for the re-light ...
    _, violations = pp._verify("portrait.relight_three_point", frame, smoothed)
    assert any("re-lighting band" in v for v in violations)
    # ... and a texture change in a non-skin operation is refused as well.
    _, violations = pp._verify("portrait.eye_clarity_enhance", frame, smoothed)
    assert any("skin micro-texture changed" in v for v in violations)
    # An identity output has an exact pore ratio of 1 and no violations.
    metrics, violations = pp._verify("portrait.teeth_whiten_natural", frame, _float_image(frame))
    assert violations == [] and metrics["pore_energy_ratio"] == pytest.approx(1.0)


def test_verifier_falls_back_to_the_full_skin_mask_when_the_pore_mask_is_empty(
    frame: pp.PortraitFrame,
) -> None:
    tiny = np.zeros_like(frame.skin_mask)
    tiny[0, 0] = tiny[0, 1] = tiny[1, 0] = 1.0  # 4 px: eroding it leaves < 16
    sparse = replace(frame, skin_mask=tiny)
    metrics, violations = pp._verify("portrait.eye_clarity_enhance", sparse, sparse.image)
    assert metrics["pore_energy_ratio"] == pytest.approx(1.0)
    assert violations == []


def test_extra_violations_encode_every_operation_specific_rule() -> None:
    v = pp._extra_violations
    assert v("portrait.blemish_cleanup", {"blemish_pixels_before": 10, "blemish_pixels_after": 5})
    assert not v(
        "portrait.blemish_cleanup", {"blemish_pixels_before": 10, "blemish_pixels_after": 2}
    )
    assert v("portrait.eye_clarity_enhance", {"eye_hf_energy_ratio": 1.1})
    assert not v("portrait.eye_clarity_enhance", {"eye_hf_energy_ratio": 1.3})
    assert v(
        "portrait.teeth_whiten_natural",
        {"teeth_luminance_before": 0.5, "teeth_luminance_after": 0.5},
    )
    assert not v(
        "portrait.teeth_whiten_natural",
        {"teeth_luminance_before": 0.5, "teeth_luminance_after": 0.6},
    )
    assert v(
        "portrait.hair_flyaway_cleanup", {"flyaway_pixels_before": 10, "flyaway_pixels_after": 4}
    )
    assert not v(
        "portrait.hair_flyaway_cleanup", {"flyaway_pixels_before": 10, "flyaway_pixels_after": 3}
    )
    assert v("portrait.relight_three_point", {"shading_light_correlation": 0.3})
    assert not v("portrait.relight_three_point", {"shading_light_correlation": 0.5})
    catch = {
        "catchlight_energy": 1.0,
        "catchlight_dx_consistency_error": 0.1,
        "catchlight_dy_mismatch": 0.1,
        "catchlight_dx_physics_error": 0.1,
    }
    assert v("portrait.catchlight_sculpt", {**catch, "catchlight_energy": 0.1}) == [
        "no visible catchlight energy was added"
    ]
    assert v("portrait.catchlight_sculpt", {**catch, "catchlight_dx_consistency_error": 2.0}) == [
        "catchlights are not placed consistently in both eyes"
    ]
    assert v("portrait.catchlight_sculpt", {**catch, "catchlight_dy_mismatch": 2.0}) == [
        "catchlights are not placed consistently in both eyes"
    ]
    assert v("portrait.catchlight_sculpt", {**catch, "catchlight_dx_physics_error": 2.5}) == [
        "catchlight offset disagrees with the key-light reflection direction"
    ]
    assert v("portrait.catchlight_sculpt", catch) == []
    bokeh = {"background_hf_energy_ratio": 0.5, "subject_hf_energy_ratio": 0.95}
    assert v("portrait.depth_bokeh_portrait", {**bokeh, "background_hf_energy_ratio": 0.9}) == [
        "background was not defocused"
    ]
    assert v("portrait.depth_bokeh_portrait", {**bokeh, "subject_hf_energy_ratio": 0.5}) == [
        "in-focus subject lost detail"
    ]
    assert v("portrait.depth_bokeh_portrait", bokeh) == []
    assert v(
        "portrait.face_symmetry_subtle",
        {"symmetry_error_before": 0.1, "symmetry_error_after": 0.1},
    ) == ["symmetry error did not decrease"]
    assert not v(
        "portrait.face_symmetry_subtle",
        {"symmetry_error_before": 0.1, "symmetry_error_after": 0.05},
    )
    assert v(
        "portrait.expression_micro_refine", {"mouth_region_change": 1.0, "far_region_change": 0.5}
    )
    assert not v(
        "portrait.expression_micro_refine", {"mouth_region_change": 3.5, "far_region_change": 1.0}
    )
    assert v(
        "portrait.expression_micro_refine", {"mouth_region_change": 3.0, "far_region_change": 1.0}
    )
    assert v("portrait.skin_retouch_natural", {}) == []


def test_catchlight_metric_handles_an_eye_window_without_added_light(
    frame: pp.PortraitFrame,
) -> None:
    # Identity output: no catchlight energy in either eye window -> NaN centroids.
    extra = pp._extra_metric("portrait.catchlight_sculpt", frame, frame.image)
    assert math.isnan(extra["catchlight_dx_consistency_error"])
    assert math.isnan(extra["catchlight_dy_mismatch"])
    assert math.isnan(extra["catchlight_dx_physics_error"])
    assert extra["catchlight_energy"] == 0.0


def test_require_pass_fails_closed_on_an_operation_that_breaks_identity(
    frame: pp.PortraitFrame, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = MappingProxyType(
        {**dict(pp._OPERATION_TABLE), "portrait.eye_clarity_enhance": lambda f: 1.0 - f.image}
    )
    monkeypatch.setattr(pp, "_OPERATION_TABLE", broken)
    result = pp.execute_portrait_operation(
        "portrait.eye_clarity_enhance", frame, signing_key=KEY, require_pass=False
    )
    assert not result.passed and result.violations
    assert result.passport is None, "a failed artifact is never sealed"
    with pytest.raises(pp.CatalogRuntimeError, match=r"unverified \(FAIL\) artifact"):
        pp.bind_artifact_passport(
            operation_id=result.operation_id,
            png_bytes=result.png_bytes,
            input_sha256=result.input_sha256,
            metrics=dict(result.metrics),
            passed=False,
            signing_key=KEY,
            job_id="j",
            project_id="p",
        )
    assert result.to_dict()["passport_bound"] is False
    with pytest.raises(pp.PortraitInvariantError) as info:
        pp.execute_portrait_operation("portrait.eye_clarity_enhance", frame, require_pass=True)
    assert info.value.operation_id == "portrait.eye_clarity_enhance"
    assert info.value.violations == result.violations
    with pytest.raises(pp.PortraitInvariantError):
        pp.run_portrait_pipeline(frame, operations=("portrait.eye_clarity_enhance",))


def test_execute_rejects_non_finite_output_from_an_operation(
    frame: pp.PortraitFrame, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = MappingProxyType(
        {
            **dict(pp._OPERATION_TABLE),
            "portrait.eye_clarity_enhance": lambda f: np.full_like(f.image, np.nan),
        }
    )
    monkeypatch.setattr(pp, "_OPERATION_TABLE", broken)
    with pytest.raises(pp.PortraitInvariantError, match="not finite"):
        pp.execute_portrait_operation("portrait.eye_clarity_enhance", frame)


# --------------------------------------------------------------------------- #
# Pipeline + materialisation
# --------------------------------------------------------------------------- #


def test_run_pipeline_composites_every_operation_into_one_digest(
    frame: pp.PortraitFrame, reports: dict[str, pp.PortraitOperationResult]
) -> None:
    ticks = iter(range(0, 10_000_000, 500))
    report = pp.run_portrait_pipeline(
        frame, signing_key=KEY, clock_ns=lambda: next(ticks, 10_000_000)
    )
    assert report.operation_count == 10 and report.all_passed
    assert [r.operation_id for r in report.results] == list(OPS)
    assert [r.output_sha256 for r in report.results] == [reports[op].output_sha256 for op in OPS]
    expected = hashlib.sha256(
        b"".join(bytes.fromhex(reports[op].output_sha256) for op in OPS)
    ).hexdigest()
    assert report.composite_sha256 == expected
    assert report.composite_sha256.startswith("e33bc77201ea90fb")
    assert report.total_elapsed_ns == 500 * 21  # 1 start + 2 per op + 1 end, 500 ns apart
    assert all(r.elapsed_ns == 500 and r.passport is not None for r in report.results)
    assert report.native_catalog_operations == tuple(
        sorted(pp.catalog_registry().list_operations())
    )
    d = report.to_dict()
    assert d["all_passed"] is True and len(d["operations"]) == 10
    assert d["native_catalog_operations"] == list(report.native_catalog_operations)
    subset = pp.run_portrait_pipeline(frame, operations=("portrait.teeth_whiten_natural",))
    assert subset.operation_count == 1 and subset.composite_sha256 != report.composite_sha256
    assert subset.results[0].passport is None


def test_write_result_png_materialises_only_the_verified_bytes(
    frame: pp.PortraitFrame, reports: dict[str, pp.PortraitOperationResult], tmp_path: Path
) -> None:
    result = reports["portrait.relight_three_point"]
    out = pp.write_result_png(result, frame, tmp_path / "nested" / "relight.png")
    assert out.read_bytes() == result.png_bytes
    assert hashlib.sha256(out.read_bytes()).hexdigest() == result.output_sha256
    # XOR the last byte: a guaranteed change (a constant substitution is a no-op
    # whenever the byte already equals the constant -- see the Ed25519 tamper test).
    tampered_png = result.png_bytes[:-1] + bytes([result.png_bytes[-1] ^ 0x01])
    assert tampered_png != result.png_bytes
    forged = replace(result, png_bytes=tampered_png)
    with pytest.raises(pp.PortraitPipelineError, match="do not match the verified digest"):
        pp.write_result_png(forged, frame, tmp_path / "forged.png")
    assert not (tmp_path / "forged.png").exists()


def test_operation_tables_are_deeply_immutable() -> None:
    for table in (pp._OPERATION_TABLE, pp._IDENTITY_FLOORS, pp._SKIN_TOUCHING, pp._PORE_GUARDED):
        assert not hasattr(table, "__setitem__") or isinstance(table, MappingProxyType)
    with pytest.raises(TypeError):
        pp._OPERATION_TABLE["x"] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        pp._IDENTITY_FLOORS["x"] = 1.0  # type: ignore[index]
    assert isinstance(pp._SKIN_TOUCHING, frozenset) and isinstance(pp._PORE_GUARDED, frozenset)


def test_extra_metric_is_empty_for_operations_without_a_specific_metric(
    frame: pp.PortraitFrame,
) -> None:
    assert pp._extra_metric("portrait.skin_retouch_natural", frame, frame.image) == {}
    # The pore guard is a strict subset of the skin-touching set the verifier relies on.
    assert pp._PORE_GUARDED <= pp._SKIN_TOUCHING
    assert "portrait.relight_three_point" in pp._SKIN_TOUCHING
    assert "portrait.relight_three_point" not in pp._PORE_GUARDED
    assert not pp._PORE_GUARDED & {"portrait.eye_clarity_enhance", "portrait.teeth_whiten_natural"}
