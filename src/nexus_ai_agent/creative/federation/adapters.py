"""Real-compute engine adapters for the NAGAR Engine Federation.

Every adapter in this module is a genuine calculation over real inputs: rational
shot geometry, Beer–Lambert optics, Procrustes alignment, CIEDE2000 continuity,
ITU-R BS.1770-4 loudness, GUM uncertainty propagation and RFC 6962 provenance.
Nothing is stubbed: an artifact is written to disk with ``O_NOFOLLOW`` and the
evidence payload carries the numbers the calculation actually produced.

Two structural rules hold for every adapter:

* the result can never be :attr:`EngineOutputClass.VERIFIED_ARTIFACT` — the
  contract layer refuses that construction, so only the master verifier can
  promote an artifact;
* a missing prerequisite (kernel, input binding, unsupported output class) is
  reported as ``BLOCKED`` instead of being papered over as a success.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from nexus_ai_agent.creative.federation.contracts import (
    ENGINE_ABI_VERSION,
    DeterminismTier,
    EngineAdapter,
    EngineExecutionRequest,
    EngineExecutionResult,
    EngineFamily,
    EngineManifest,
    EngineOutputClass,
    EngineResourceProfile,
    ExecutionStatus,
    VerificationEpistemicState,
    atomic_write_authorized_bytes,
    canonical_digest,
    decode_pcm_wav,
    decode_rgb_png,
    encode_pcm_wav,
    encode_rgb_png,
    fraction_from_text,
    fraction_to_text,
    jsonable_value,
    neumaier_sum,
    read_regular_file,
    require_exact_fraction,
    require_float,
    require_int,
    require_str,
    rfc6962_merkle_root,
    sha256_hex,
    symmetric_eigenvectors,
    validate_psd_matrix,
    verify_input_binding,
)

# --------------------------------------------------------------------------- #
# Operation identifiers (namespaced under ``nef.`` so they never collide with
# the studio core's registered creative operation ids)
# --------------------------------------------------------------------------- #

OP_SHOT_PLAN = "nef.direct.shot_plan"
OP_PASS_COMPILE = "nef.direct.pass_compile"
OP_ENVIRONMENT_RENDER = "nef.visual.environment_render"
OP_IDENTITY_LOCK = "nef.visual.identity_lock"
OP_CONTINUITY_CHECK = "nef.temporal.continuity_check"
OP_AUDIO_MASTER = "nef.audio.master"
OP_PHYSICS_AUDIT = "nef.verify.physics_audit"
OP_GOVERNANCE_SEAL = "nef.verify.governance_seal"
OP_PACK_EDIT = "nef.pack.edit"
OP_PACK_CAPTION = "nef.pack.caption"
OP_PACK_DELIVERY = "nef.pack.delivery"
OP_PACK_MOTION = "nef.pack.motion"
OP_PACK_SCENE = "nef.pack.scene"
OP_PACK_PORTRAIT = "nef.pack.portrait"
OP_PACK_SLIDESHOW = "nef.pack.slideshow"

#: Pack name -> (operation id, required kernels).
PACK_SPECS: dict[str, tuple[str, tuple[str, ...]]] = {
    "EDIT": (OP_PACK_EDIT, ()),
    "CAPTION": (OP_PACK_CAPTION, ()),
    "DELIVERY": (OP_PACK_DELIVERY, ()),
    "MOTION": (OP_PACK_MOTION, ()),
    "SCENE": (OP_PACK_SCENE, ("scene_neural_kernel",)),
    "PORTRAIT": (OP_PACK_PORTRAIT, ("portrait_neural_kernel",)),
    "SLIDESHOW": (OP_PACK_SLIDESHOW, ()),
}

#: The 180-degree and 30-degree laws demand exact rational-tolerant comparisons.
_ANGLE_EPSILON = 1e-9


# --------------------------------------------------------------------------- #
# Small shared helpers
# --------------------------------------------------------------------------- #


def _one(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a mapping, got {type(value).__name__}")
    return value


def _param(parameters: Mapping[str, object], key: str) -> object:
    if key not in parameters:
        raise ValueError(f"missing required parameter {key!r}")
    return parameters[key]


def _param_float(
    parameters: Mapping[str, object], key: str, *, default: float | None = None
) -> float:
    if key not in parameters:
        if default is None:
            raise ValueError(f"missing required parameter {key!r}")
        return default
    return require_float(parameters[key], key)


def _param_int(parameters: Mapping[str, object], key: str, *, default: int | None = None) -> int:
    if key not in parameters:
        if default is None:
            raise ValueError(f"missing required parameter {key!r}")
        return default
    return require_int(parameters[key], key)


def _sequence(value: object, name: str) -> Sequence[object]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise TypeError(f"{name} must be a list or tuple, got {type(value).__name__}")
    return value


def _float_row(value: object, name: str, *, width: int | None = None) -> list[float]:
    items = _sequence(value, name)
    if width is not None and len(items) != width:
        raise ValueError(f"{name} must have {width} entries, got {len(items)}")
    return [require_float(item, name) for item in items]


def _float_matrix(value: object, name: str) -> list[list[float]]:
    rows = _sequence(value, name)
    matrix = [_float_row(row, f"{name} row") for row in rows]
    if not matrix:
        raise ValueError(f"{name} must be non-empty")
    if any(len(row) != len(matrix) for row in matrix):
        raise ValueError(f"{name} must be square")
    return matrix


def _exact(value: object, name: str) -> Fraction:
    if isinstance(value, str):
        return fraction_from_text(value)
    return require_exact_fraction(value, name)


def _json_bytes(payload: object) -> bytes:
    return (
        json.dumps(jsonable_value(payload), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")


def _parameters_digest(request: EngineExecutionRequest) -> str:
    if request.parameters_digest:
        return request.parameters_digest
    return canonical_digest(jsonable_value(request.parameters))


def _case_id(request: EngineExecutionRequest, manifest: EngineManifest) -> str:
    return canonical_digest(
        {
            "execution_id": request.execution_id,
            "parameters_digest": _parameters_digest(request),
            "engine_id": manifest.engine_id,
            "fencing_epoch": request.fencing_epoch,
            "seed": request.seed,
        }
    )


def _execution_key(request: EngineExecutionRequest, manifest: EngineManifest) -> str:
    from nexus_ai_agent.creative.federation.contracts import (
        compute_deterministic_execution_key,
    )

    return compute_deterministic_execution_key(
        input_digests=request.input_asset_digests,
        plan_digest=canonical_digest(jsonable_value(request.parameters)),
        engine_id=manifest.engine_id,
        engine_version=manifest.engine_version,
        abi_version=manifest.abi_version,
        parameters_digest=_parameters_digest(request),
        color_profile=request.color_profile,
        timebase=request.timebase,
        seed=request.seed,
    )


def _write_artifact(target: str, payload: bytes, staging_root: str) -> tuple[str, int]:
    """Atomically publish ``payload``; a re-run must reproduce identical bytes.

    Verification probes are re-runnable, so re-publishing the same execution under
    the same bytes is allowed (and reuses the file), while a *different* payload
    under the same identity is refused rather than silently overwritten.
    """
    candidate = Path(target)
    if candidate.exists() or candidate.is_symlink():
        existing = read_regular_file(candidate)
        if existing != payload:
            raise ValueError(
                f"refusing to overwrite an existing, different artifact: {candidate.name}"
            )
        return sha256_hex(existing), len(existing)
    return atomic_write_authorized_bytes(payload, target, staging_root)


def _refusal_output_class(request: EngineExecutionRequest) -> EngineOutputClass:
    """A refusal can never be reported as a VERIFIED_ARTIFACT (construction lock)."""
    if request.output_class is EngineOutputClass.VERIFIED_ARTIFACT:
        return EngineOutputClass.EXECUTION
    return request.output_class


def _non_success(
    request: EngineExecutionRequest,
    manifest: EngineManifest,
    *,
    status: ExecutionStatus,
    verdict: VerificationEpistemicState,
    reason: str,
) -> EngineExecutionResult:
    return EngineExecutionResult(
        execution_id=request.execution_id,
        engine_id=manifest.engine_id,
        engine_version=manifest.engine_version,
        output_class=_refusal_output_class(request),
        status=status,
        execution_key=_execution_key(request, manifest),
        fencing_epoch=request.fencing_epoch,
        candidate_artifact_path=None,
        candidate_artifact_digest=None,
        candidate_size_bytes=0,
        evidence_payload={"reason": reason},
        evidence_digest=canonical_digest({"reason": reason}),
        epistemic_verdict=verdict,
        quality_score=0.0,
        quality_uncertainty=0.0,
        diagnostics=(reason,),
    )


def _blocked(
    request: EngineExecutionRequest, manifest: EngineManifest, reason: str
) -> EngineExecutionResult:
    return _non_success(
        request,
        manifest,
        status=ExecutionStatus.BLOCKED,
        verdict=VerificationEpistemicState.BLOCKED,
        reason=reason,
    )


def _failed(
    request: EngineExecutionRequest, manifest: EngineManifest, reason: str
) -> EngineExecutionResult:
    return _non_success(
        request,
        manifest,
        status=ExecutionStatus.FAILED,
        verdict=VerificationEpistemicState.VIOLATED,
        reason=reason,
    )


def _succeed(
    request: EngineExecutionRequest,
    manifest: EngineManifest,
    *,
    artifact_name: str,
    artifact_bytes: bytes,
    evidence: Mapping[str, object],
    verdict: VerificationEpistemicState = VerificationEpistemicState.PASS,
    quality: float = 1.0,
    uncertainty: float = 0.0,
    diagnostics: Sequence[str] = (),
) -> EngineExecutionResult:
    """Write the artifact atomically, then build the sealed candidate result."""
    target = os.path.join(request.staging_output_dir, f"{request.execution_id}.{artifact_name}")
    digest, size = _write_artifact(target, artifact_bytes, request.staging_output_dir)
    enriched = dict(evidence)
    enriched["artifact"] = {
        "file": os.path.basename(target),
        "digest": digest,
        "size_bytes": size,
        "engine_id": manifest.engine_id,
        "operation_id": request.operation_id,
        "output_class": request.output_class.value,
    }
    return EngineExecutionResult(
        execution_id=request.execution_id,
        engine_id=manifest.engine_id,
        engine_version=manifest.engine_version,
        output_class=request.output_class,
        status=ExecutionStatus.SUCCEEDED,
        execution_key=_execution_key(request, manifest),
        fencing_epoch=request.fencing_epoch,
        candidate_artifact_path=target,
        candidate_artifact_digest=digest,
        candidate_size_bytes=size,
        evidence_payload=enriched,
        evidence_digest=canonical_digest(jsonable_value(enriched)),
        epistemic_verdict=verdict,
        quality_score=quality,
        quality_uncertainty=uncertainty,
        diagnostics=tuple(diagnostics),
    )


def _input_assets(request: EngineExecutionRequest) -> tuple[Path, ...]:
    return verify_input_binding(request)


def _dot(left: Sequence[float], right: Sequence[float]) -> float:
    return neumaier_sum(a * b for a, b in zip(left, right, strict=True))


def _norm(values: Sequence[float]) -> float:
    return math.sqrt(_dot(values, values))


def _sub(left: Sequence[float], right: Sequence[float]) -> tuple[float, ...]:
    return tuple(a - b for a, b in zip(left, right, strict=True))


def _normalize(values: Sequence[float]) -> tuple[float, ...]:
    length = _norm(values)
    if length <= 0.0:
        raise ValueError("cannot normalise a zero-length vector")
    return tuple(value / length for value in values)


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _matmul(left: Sequence[Sequence[float]], right: Sequence[Sequence[float]]) -> list[list[float]]:
    rows = len(left)
    inner = len(right)
    cols = len(right[0])
    return [
        [neumaier_sum(left[i][k] * right[k][j] for k in range(inner)) for j in range(cols)]
        for i in range(rows)
    ]


def _transpose(matrix: Sequence[Sequence[float]]) -> list[list[float]]:
    return [list(row) for row in zip(*matrix, strict=True)]


def _frobenius(matrix: Sequence[Sequence[float]]) -> float:
    return math.sqrt(neumaier_sum(value * value for row in matrix for value in row))


class _NefAdapter(EngineAdapter):
    """Shared guard rails: output-class limits, input binding, honest failures."""

    manifest: EngineManifest

    def execute(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        guard = self._guard(request)
        if guard is not None:
            return guard
        try:
            return self._run(request)
        except (ValueError, KeyError, TypeError) as exc:
            return _blocked(request, self.manifest, f"invalid_request:{type(exc).__name__}:{exc}")

    def _guard(self, request: EngineExecutionRequest) -> EngineExecutionResult | None:
        if not isinstance(request, EngineExecutionRequest):
            raise TypeError("request must be an EngineExecutionRequest")
        if request.output_class is EngineOutputClass.VERIFIED_ARTIFACT:
            return _blocked(request, self.manifest, "engines_cannot_emit_verified_artifacts")
        if request.operation_id != self.manifest.supported_operations[0]:
            return _blocked(request, self.manifest, f"unsupported_operation:{request.operation_id}")
        if request.output_class is EngineOutputClass.PREVIEW and not (
            self.manifest.supports_preview
        ):
            return _blocked(request, self.manifest, "preview_not_supported")
        if request.output_class is EngineOutputClass.EXECUTION and not (
            self.manifest.supports_master
        ):
            return _blocked(request, self.manifest, "master_not_supported")
        return None

    def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# AETHEL — director planning: the 180-degree and 30-degree laws
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _ShotDirective:
    shot_id: str
    camera: tuple[float, float]
    frames: int
    j_cut: Fraction
    l_cut: Fraction


def _parse_shots(parameters: Mapping[str, object]) -> tuple[_ShotDirective, ...]:
    raw_shots = _sequence(_param(parameters, "shots"), "shots")
    if not raw_shots:
        raise ValueError("shots must not be empty")
    shots: list[_ShotDirective] = []
    for index, raw in enumerate(raw_shots):
        entry = _one(raw, f"shots[{index}]")
        camera = _float_row(_param(entry, "camera"), f"shots[{index}].camera", width=2)
        shots.append(
            _ShotDirective(
                shot_id=require_str(_param(entry, "shot_id"), "shot_id"),
                camera=(camera[0], camera[1]),
                frames=require_int(_param(entry, "frames"), "frames", minimum=1),
                j_cut=_exact(entry.get("j_cut", "0/1"), "j_cut"),
                l_cut=_exact(entry.get("l_cut", "0/1"), "l_cut"),
            )
        )
    if len({shot.shot_id for shot in shots}) != len(shots):
        raise ValueError("shot ids must be unique")
    return tuple(shots)


def _director_resource_profile() -> EngineResourceProfile:
    return EngineResourceProfile(
        cpu_cores=2,
        ram_mb=512,
        vram_mb=0,
        disk_mb=256,
        requires_gpu=False,
        requires_network_egress=False,
        estimated_latency_ms=40.0,
        estimated_cost_units=0.5,
        base_failure_risk=0.01,
        quality_mean=0.95,
        quality_std=0.01,
    )


class AethelDirectorAdapter(_NefAdapter):
    """Parses a shot plan and proves the line-of-action and camera-separation laws."""

    def __init__(self) -> None:
        self.manifest = EngineManifest(
            engine_id="nagar.aethel.director.v1",
            family=EngineFamily.DIRECTOR_PLANNING,
            engine_version="1.0.0",
            abi_version=ENGINE_ABI_VERSION,
            supported_operations=(OP_SHOT_PLAN,),
            determinism=DeterminismTier.BIT_EXACT,
            supports_preview=True,
            supports_master=True,
            resource_profile=_director_resource_profile(),
        )

    def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        parameters = request.parameters
        scene_id = require_str(_param(parameters, "scene_id"), "scene_id")
        axis = _normalize(_float_row(_param(parameters, "axis_normal"), "axis_normal", width=2))
        midpoint = _float_row(_param(parameters, "subject_midpoint"), "subject_midpoint", width=2)
        shots = _parse_shots(parameters)
        frame_rate = request.timebase.frame_rate

        views: list[tuple[float, ...]] = []
        sides: list[int] = []
        for index, shot in enumerate(shots):
            offset = _sub(shot.camera, midpoint)
            views.append(_normalize(offset))
            projection = _dot(offset, axis)
            if abs(projection) <= _ANGLE_EPSILON:
                return _failed(
                    request,
                    self.manifest,
                    f"line_of_action:shot_{index}_camera_on_the_axis",
                )
            sides.append(1 if projection > 0.0 else -1)

        for index in range(1, len(sides)):
            if sides[index] != sides[index - 1]:
                return _failed(
                    request,
                    self.manifest,
                    f"line_of_action:crossed_between_shots_{index - 1}_and_{index}",
                )

        min_angle = math.pi
        for index in range(1, len(views)):
            angle = math.acos(_clip(_dot(views[index - 1], views[index]), -1.0, 1.0))
            min_angle = min(min_angle, angle)
            if angle < math.pi / 6.0 - _ANGLE_EPSILON:
                return _failed(
                    request,
                    self.manifest,
                    f"camera_separation:shots_{index - 1}_and_{index}_angle_below_30deg",
                )

        timeline: list[dict[str, object]] = []
        j_cuts: list[dict[str, object]] = []
        l_cuts: list[dict[str, object]] = []
        cursor = Fraction(0)
        for shot in shots:
            duration = Fraction(shot.frames, 1) / frame_rate
            timeline.append(
                {
                    "shot_id": shot.shot_id,
                    "start": fraction_to_text(cursor),
                    "end": fraction_to_text(cursor + duration),
                    "frames": shot.frames,
                }
            )
            if shot.j_cut > 0:
                j_cuts.append(
                    {
                        "shot_id": shot.shot_id,
                        "audio_lead": fraction_to_text(shot.j_cut),
                        "audio_in": fraction_to_text(cursor - shot.j_cut),
                    }
                )
            if shot.l_cut > 0:
                l_cuts.append(
                    {
                        "shot_id": shot.shot_id,
                        "audio_lag": fraction_to_text(shot.l_cut),
                        "audio_out": fraction_to_text(cursor + duration + shot.l_cut),
                    }
                )
            cursor += duration

        min_separation = math.degrees(min_angle) if len(views) > 1 else 180.0
        plan = {
            "scene_id": scene_id,
            "frame_rate": fraction_to_text(frame_rate),
            "axis_normal": [axis[0], axis[1]],
            "subject_midpoint": midpoint,
            "shots": timeline,
            "total_duration": fraction_to_text(cursor),
            "laws": {
                "line_of_action_180": "PASS",
                "camera_separation_30": "PASS",
                "min_separation_deg": min_separation,
            },
            "j_cuts": j_cuts,
            "l_cuts": l_cuts,
        }
        return _succeed(
            request,
            self.manifest,
            artifact_name="shot_plan.json",
            artifact_bytes=_json_bytes(plan),
            evidence={
                "scene_id": scene_id,
                "shot_count": len(shots),
                "min_separation_deg": min_separation,
                "total_duration": fraction_to_text(cursor),
                "j_cut_count": len(j_cuts),
                "l_cut_count": len(l_cuts),
            },
            quality=0.99,
            uncertainty=0.0,
        )


# --------------------------------------------------------------------------- #
# TITAN — feature-film pass compiler
# --------------------------------------------------------------------------- #


class TitanPassCompilerAdapter(_NefAdapter):
    """Binds PROPOSED passes to concrete, revision-bound compiled specifications."""

    KNOWN_PASSES = (
        "story_layout",
        "environment_pass",
        "character_pass",
        "continuity_pass",
        "audio_master_pass",
        "reality_audit_pass",
    )

    def __init__(self) -> None:
        self.manifest = EngineManifest(
            engine_id="nagar.titan.compiler.v1",
            family=EngineFamily.DIRECTOR_PLANNING,
            engine_version="1.0.0",
            abi_version=ENGINE_ABI_VERSION,
            supported_operations=(OP_PASS_COMPILE,),
            determinism=DeterminismTier.BIT_EXACT,
            supports_preview=True,
            supports_master=True,
            resource_profile=EngineResourceProfile(
                cpu_cores=2,
                ram_mb=768,
                vram_mb=0,
                disk_mb=512,
                requires_gpu=False,
                requires_network_egress=False,
                estimated_latency_ms=60.0,
                estimated_cost_units=0.8,
                base_failure_risk=0.01,
                quality_mean=0.94,
                quality_std=0.02,
            ),
        )

    def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        parameters = request.parameters
        raw_passes = _sequence(_param(parameters, "passes"), "passes")
        if not raw_passes:
            return _failed(request, self.manifest, "no_passes_declared")
        target_duration = _exact(_param(parameters, "target_duration"), "target_duration")
        known_digests = set(request.input_asset_digests)

        compiled: list[dict[str, object]] = []
        total = Fraction(0)
        for index, raw in enumerate(raw_passes):
            entry = _one(raw, f"passes[{index}]")
            pass_id = require_str(_param(entry, "pass_id"), "pass_id")
            if pass_id not in self.KNOWN_PASSES:
                return _failed(request, self.manifest, f"unknown_pass_id:{pass_id}")
            status = require_str(_param(entry, "status"), "status")
            if status != "PROPOSED":
                return _failed(request, self.manifest, f"pass_{pass_id}_is_not_PROPOSED:{status}")
            duration = _exact(entry.get("duration", "0/1"), f"passes[{index}].duration")
            if duration < 0:
                return _failed(request, self.manifest, f"pass_{pass_id}_has_negative_duration")
            digests = _sequence(entry.get("input_asset_digests", ()), "input_asset_digests")
            bound: list[str] = []
            for digest in digests:
                text = require_str(digest, "input_asset_digest")
                if text not in known_digests:
                    return _failed(
                        request,
                        self.manifest,
                        f"pass_{pass_id}_binds_unverified_asset:{text[:16]}",
                    )
                bound.append(text)
            total += duration
            compiled.append(
                {
                    "pass_id": pass_id,
                    "status": "COMPILED",
                    "duration": fraction_to_text(duration),
                    "input_asset_digests": sorted(bound),
                    "revision_id": request.base_revision_id,
                }
            )

        if total != target_duration:
            return _failed(
                request,
                self.manifest,
                "duration_not_conserved:"
                f"{fraction_to_text(total)}!={fraction_to_text(target_duration)}",
            )

        specification = {
            "revision_id": request.base_revision_id,
            "target_duration": fraction_to_text(target_duration),
            "compiled_duration": fraction_to_text(total),
            "passes": compiled,
        }
        return _succeed(
            request,
            self.manifest,
            artifact_name="compiled_passes.json",
            artifact_bytes=_json_bytes(specification),
            evidence={
                "pass_count": len(compiled),
                "compiled_duration": fraction_to_text(total),
                "target_duration": fraction_to_text(target_duration),
            },
            quality=0.97,
            uncertainty=0.0,
        )


# --------------------------------------------------------------------------- #
# ATLAS -- volumetric lighting, phase function and circle of confusion
# --------------------------------------------------------------------------- #


def beer_lambert_transmittance(optical_depth_values: Sequence[float]) -> float:
    """``T = exp(-sum_k sigma_t(s_k) ds_k)`` with compensated summation."""
    optical_depth = neumaier_sum(optical_depth_values)
    if optical_depth < 0:
        raise ValueError("optical depth must be >= 0")
    return math.exp(-optical_depth)


def henyey_greenstein_phase(cos_theta: float, anisotropy_g: float) -> float:
    """Henyey-Greenstein phase function ``p(cos theta; g)`` in ``sr^-1``."""
    if not -1.0 <= cos_theta <= 1.0:
        raise ValueError("cos_theta must be in [-1, 1]")
    if not -1.0 < anisotropy_g < 1.0:
        raise ValueError("anisotropy_g must be strictly inside (-1, 1)")
    numerator = 1.0 - anisotropy_g * anisotropy_g
    denominator = (
        4.0 * math.pi * math.pow(1.0 + anisotropy_g**2 - 2.0 * anisotropy_g * cos_theta, 1.5)
    )
    return numerator / denominator


def circle_of_confusion_mm(
    *, focal_length_mm: float, f_number: float, focus_distance_m: float, subject_distance_m: float
) -> float:
    """Thin-lens CoC in millimetres: ``|S2-S1|/S2 * f^2 / (N (S1 - f))``."""
    if focal_length_mm <= 0 or f_number <= 0:
        raise ValueError("focal_length_mm and f_number must be > 0")
    focal_length_m = focal_length_mm / 1000.0
    if subject_distance_m <= focal_length_m:
        raise ValueError("subject_distance_m must be beyond the focal length")
    if focus_distance_m <= focal_length_m:
        raise ValueError("focus_distance_m must be beyond the focal length")
    blur_fraction = abs(subject_distance_m - focus_distance_m) / subject_distance_m
    aperture_term = focal_length_m**2 / (f_number * (focus_distance_m - focal_length_m))
    return blur_fraction * aperture_term * 1000.0


class AtlasEnvironmentAdapter(_NefAdapter):
    """Renders a real volumetric-lighting frame from optics, not a placeholder."""

    def __init__(self) -> None:
        self.manifest = EngineManifest(
            engine_id="nagar.atlas.environment.v1",
            family=EngineFamily.PHYSICAL_VISUAL,
            engine_version="1.0.0",
            abi_version=ENGINE_ABI_VERSION,
            supported_operations=(OP_ENVIRONMENT_RENDER,),
            determinism=DeterminismTier.NUMERICAL_BOUNDED,
            supports_preview=True,
            supports_master=True,
            resource_profile=EngineResourceProfile(
                cpu_cores=4,
                ram_mb=1536,
                vram_mb=1024,
                disk_mb=1024,
                requires_gpu=False,
                requires_network_egress=False,
                estimated_latency_ms=120.0,
                estimated_cost_units=1.5,
                base_failure_risk=0.02,
                quality_mean=0.96,
                quality_std=0.02,
            ),
        )

    def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        parameters = request.parameters
        sigma = _float_row(_param(parameters, "sigma_t_per_m"), "sigma_t_per_m")
        segment_length = _param_float(parameters, "segment_length_m", default=0.25)
        cos_theta = _param_float(parameters, "cos_theta", default=0.95)
        anisotropy_g = _param_float(parameters, "anisotropy_g", default=0.4)
        focal_length_mm = _param_float(parameters, "focal_length_mm", default=50.0)
        f_number = _param_float(parameters, "f_number", default=2.8)
        focus_distance = _param_float(parameters, "focus_distance_m", default=2.0)
        subject_distance = _param_float(parameters, "subject_distance_m", default=3.0)
        width = _param_int(parameters, "width", default=32)
        height = _param_int(parameters, "height", default=18)

        if not sigma:
            return _failed(request, self.manifest, "empty_extinction_profile")
        if segment_length <= 0:
            return _failed(request, self.manifest, "segment_length_m_must_be_positive")
        if any(value < 0 for value in sigma):
            return _failed(request, self.manifest, "negative_extinction_coefficient")
        try:
            phase = henyey_greenstein_phase(cos_theta, anisotropy_g)
            coc_mm = circle_of_confusion_mm(
                focal_length_mm=focal_length_mm,
                f_number=f_number,
                focus_distance_m=focus_distance,
                subject_distance_m=subject_distance,
            )
        except ValueError as exc:
            return _failed(request, self.manifest, f"optics_law_violated:{exc}")

        per_segment = [value * segment_length for value in sigma]
        total_transmittance = beer_lambert_transmittance(per_segment)
        total_depth = neumaier_sum(per_segment)
        rows: list[bytes] = []
        for depth_index in range(height):
            fraction_of_depth = (depth_index + 1) / height
            transmittance = math.exp(-total_depth * fraction_of_depth)
            row = bytearray()
            for x_index in range(width):
                lateral = 1.0 - abs((x_index + 0.5) / width - 0.5) * 2.0
                intensity = transmittance * (0.35 + 0.65 * max(lateral, 0.0))
                scaled = int(round(_clip(intensity, 0.0, 1.0) * 255.0))
                row.extend((scaled, int(scaled * 0.92), int(scaled * 0.78)))
            rows.append(bytes(row))

        return _succeed(
            request,
            self.manifest,
            artifact_name="environment_frame.png",
            artifact_bytes=encode_rgb_png(width, height, rows),
            evidence={
                "transmittance": total_transmittance,
                "optical_depth": total_depth,
                "phase_function": phase,
                "anisotropy_g": anisotropy_g,
                "circle_of_confusion_mm": coc_mm,
                "frame": {
                    "width": width,
                    "height": height,
                    "bit_depth": 8,
                    "color_type": "RGB",
                },
            },
            quality=0.95,
            uncertainty=0.01,
        )


# --------------------------------------------------------------------------- #
# MORPHEUS -- cranial/skeletal identity lock
# --------------------------------------------------------------------------- #


def _centroid(points: Sequence[Sequence[float]]) -> list[float]:
    count = len(points)
    return [neumaier_sum(point[axis] for point in points) / count for axis in range(3)]


def _centred(points: Sequence[Sequence[float]]) -> list[list[float]]:
    centre = _centroid(points)
    return [[point[axis] - centre[axis] for axis in range(3)] for point in points]


def orthogonal_procrustes_residual(
    reference: Sequence[Sequence[float]],
    posed: Sequence[Sequence[float]],
    *,
    singular_floor: float = 1e-12,
) -> tuple[float, float]:
    """Optimal-rotation residual and Gramian condition number for two 3-D point sets.

    ``C = Xc^T Yc`` is decomposed with the exact eigendecomposition of ``C^T C``,
    so a rank-deficient (degenerate) landmark set is refused rather than aligned
    by an arbitrary rotation.
    """
    if len(reference) != len(posed):
        raise ValueError("reference and posed landmark sets must have equal size")
    if len(reference) < 3:
        raise ValueError("at least three landmarks are required")
    left = _centred(reference)
    right = _centred(posed)
    left_norm = _frobenius(left)
    if left_norm <= singular_floor:
        raise ValueError("reference landmarks are degenerate (zero spread)")
    cross = _matmul(_transpose(left), right)
    values, columns = symmetric_eigenvectors(_matmul(_transpose(cross), cross))
    if values[0] <= singular_floor:
        raise ValueError("posed landmarks are degenerate (rank-deficient Gramian)")
    vectors = [[columns[column][row] for column in range(3)] for row in range(3)]
    scaled = _matmul(cross, vectors)
    for row in range(3):
        for column in range(3):
            scaled[row][column] = scaled[row][column] / math.sqrt(values[column])
    rotation = _matmul(scaled, _transpose(vectors))
    aligned = _matmul(left, rotation)
    residual = _frobenius(
        [[aligned[row][axis] - right[row][axis] for axis in range(3)] for row in range(len(left))]
    )
    condition = math.sqrt(values[-1] / values[0])
    return residual / left_norm, condition


def _blank_canvas(width: int, height: int) -> list[bytearray]:
    return [bytearray([8, 10, 14] * width) for _ in range(height)]


def _put_pixel(rows: list[bytearray], x: int, y: int, colour: tuple[int, int, int]) -> None:
    if 0 <= y < len(rows) and 0 <= x < len(rows[0]) // 3:
        rows[y][x * 3 : x * 3 + 3] = bytes(colour)


def _draw_line(
    rows: list[bytearray],
    start: tuple[int, int],
    end: tuple[int, int],
    colour: tuple[int, int, int],
) -> None:
    x0, y0 = start
    x1, y1 = end
    delta_x = abs(x1 - x0)
    delta_y = -abs(y1 - y0)
    step_x = 1 if x0 < x1 else -1
    step_y = 1 if y0 < y1 else -1
    error = delta_x + delta_y
    while True:
        _put_pixel(rows, x0, y0, colour)
        if x0 == x1 and y0 == y1:
            return
        doubled = 2 * error
        if doubled >= delta_y:
            error += delta_y
            x0 += step_x
        if doubled <= delta_x:
            error += delta_x
            y0 += step_y


def _project(point: Sequence[float], width: int, height: int) -> tuple[int, int]:
    return (
        int(round((_clip(point[0], -1.0, 1.0) * 0.5 + 0.5) * (width - 1))),
        int(round((0.5 - _clip(point[1], -1.0, 1.0) * 0.5) * (height - 1))),
    )


class MorpheusIdentityAdapter(_NefAdapter):
    """Locks a rendered identity to a reference via Procrustes, bones and albedo."""

    def __init__(self) -> None:
        self.manifest = EngineManifest(
            engine_id="nagar.morpheus.identity.v1",
            family=EngineFamily.PHYSICAL_VISUAL,
            engine_version="1.0.0",
            abi_version=ENGINE_ABI_VERSION,
            supported_operations=(OP_IDENTITY_LOCK,),
            determinism=DeterminismTier.NUMERICAL_BOUNDED,
            supports_preview=True,
            supports_master=True,
            resource_profile=EngineResourceProfile(
                cpu_cores=4,
                ram_mb=2048,
                vram_mb=2048,
                disk_mb=1024,
                requires_gpu=False,
                requires_network_egress=False,
                estimated_latency_ms=180.0,
                estimated_cost_units=2.2,
                base_failure_risk=0.03,
                quality_mean=0.93,
                quality_std=0.03,
            ),
        )

    def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        parameters = request.parameters
        reference = [
            _float_row(point, "reference_landmarks", width=3)
            for point in _sequence(_param(parameters, "reference_landmarks"), "reference_landmarks")
        ]
        posed = [
            _float_row(point, "posed_landmarks", width=3)
            for point in _sequence(_param(parameters, "posed_landmarks"), "posed_landmarks")
        ]
        if len(reference) != len(posed):
            return _failed(request, self.manifest, "landmark_count_mismatch")
        tau_procrustes = _param_float(parameters, "tau_procrustes", default=0.05)
        tau_bone = _param_float(parameters, "tau_bone", default=0.01)
        width = _param_int(parameters, "width", default=48)
        height = _param_int(parameters, "height", default=48)

        try:
            residual, condition = orthogonal_procrustes_residual(reference, posed)
        except ValueError as exc:
            return _failed(request, self.manifest, f"procrustes_law_violated:{exc}")
        if residual > tau_procrustes:
            return _failed(request, self.manifest, f"procrustes_residual_exceeded:{residual:.6f}")

        max_bone_deviation = 0.0
        bones = _sequence(parameters.get("bones", ()), "bones")
        for index, raw_bone in enumerate(bones):
            bone_entry = _sequence(raw_bone, f"bones[{index}]")
            if len(bone_entry) != 3:
                return _failed(request, self.manifest, f"bone_{index}_malformed")
            first = require_int(bone_entry[0], "bone head", minimum=0)
            second = require_int(bone_entry[1], "bone tail", minimum=0)
            if first >= len(posed) or second >= len(posed) or first == second:
                return _failed(request, self.manifest, f"bone_{index}_references_missing_landmark")
            initial = _exact(bone_entry[2], f"bones[{index}].initial_length")
            if initial <= 0:
                return _failed(request, self.manifest, f"bone_{index}_initial_length_not_positive")
            current = _norm(_sub(posed[first], posed[second]))
            deviation = abs(current - float(initial)) / float(initial)
            max_bone_deviation = max(max_bone_deviation, deviation)
            if deviation > tau_bone:
                return _failed(
                    request,
                    self.manifest,
                    f"skeletal_bone_length_drift:bone_{index}:{deviation:.6f}",
                )

        albedo = _sequence(parameters.get("albedo", ()), "albedo")
        for index, raw_albedo in enumerate(albedo):
            albedo_entry = _one(raw_albedo, f"albedo[{index}]")
            diffuse = _float_row(
                _param(albedo_entry, "diffuse"), f"albedo[{index}].diffuse", width=3
            )
            specular = _float_row(
                _param(albedo_entry, "specular"), f"albedo[{index}].specular", width=3
            )
            for channel, (diffuse_value, specular_value) in enumerate(
                zip(diffuse, specular, strict=True)
            ):
                if diffuse_value < 0 or specular_value < 0:
                    return _failed(request, self.manifest, f"albedo_{index}_negative")
                if neumaier_sum((diffuse_value, specular_value)) > 1.0 + 1e-12:
                    return _failed(
                        request,
                        self.manifest,
                        f"albedo_energy_not_conserved:albedo_{index}:channel_{channel}",
                    )

        rows = _blank_canvas(width, height)
        projected = [_project(point, width, height) for point in posed]
        for raw_bone in bones:
            bone_entry = _sequence(raw_bone, "bones")
            _draw_line(
                rows,
                projected[require_int(bone_entry[0], "bone head", minimum=0)],
                projected[require_int(bone_entry[1], "bone tail", minimum=0)],
                (64, 200, 255),
            )
        for x_index, y_index in projected:
            for delta_y in (-1, 0, 1):
                for delta_x in (-1, 0, 1):
                    _put_pixel(rows, x_index + delta_x, y_index + delta_y, (255, 180, 90))
        frame = encode_rgb_png(width, height, [bytes(row) for row in rows])
        frame_target = os.path.join(
            request.staging_output_dir, f"{request.execution_id}.identity_keyframe.png"
        )
        frame_digest, frame_size = atomic_write_authorized_bytes(
            frame, frame_target, request.staging_output_dir
        )

        certificate = {
            "revision_id": request.base_revision_id,
            "landmark_count": len(posed),
            "procrustes_residual": residual,
            "gramian_condition_number": condition,
            "max_bone_deviation": max_bone_deviation,
            "bone_count": len(bones),
            "keyframe": {
                "file": os.path.basename(frame_target),
                "digest": frame_digest,
                "size_bytes": frame_size,
            },
        }
        return _succeed(
            request,
            self.manifest,
            artifact_name="identity_certificate.json",
            artifact_bytes=_json_bytes(certificate),
            evidence={
                "procrustes_residual": residual,
                "gramian_condition_number": condition,
                "max_bone_deviation": max_bone_deviation,
                "keyframe_digest": frame_digest,
            },
            quality=0.94,
            uncertainty=0.02,
        )


# --------------------------------------------------------------------------- #
# Colour science for CHRONOS (sRGB -> linear -> XYZ -> L*a*b* -> CIEDE2000)
# --------------------------------------------------------------------------- #

_SRGB_TO_XYZ = (
    (0.4124564, 0.3575761, 0.1804375),
    (0.2126729, 0.7151522, 0.0721750),
    (0.0193339, 0.1191920, 0.9503041),
)
_D65_WHITE = (0.95047, 1.0, 1.08883)
_LAB_EPSILON = 216.0 / 24389.0
_LAB_KAPPA = 24389.0 / 27.0


def srgb_channel_to_linear(value: float) -> float:
    """IEC 61966-2-1 EOTF for one ``[0, 1]`` channel."""
    if not 0.0 <= value <= 1.0:
        raise ValueError("sRGB channel must be in [0, 1]")
    if value <= 0.04045:
        return value / 12.92
    return math.pow((value + 0.055) / 1.055, 2.4)


def srgb_to_xyz(rgb: Sequence[float]) -> tuple[float, float, float]:
    linear = [srgb_channel_to_linear(_clip(channel, 0.0, 1.0)) for channel in rgb]
    return (
        neumaier_sum(_SRGB_TO_XYZ[0][k] * linear[k] for k in range(3)),
        neumaier_sum(_SRGB_TO_XYZ[1][k] * linear[k] for k in range(3)),
        neumaier_sum(_SRGB_TO_XYZ[2][k] * linear[k] for k in range(3)),
    )


def _lab_curve(value: float) -> float:
    if value > _LAB_EPSILON:
        return math.pow(value, 1.0 / 3.0)
    return (_LAB_KAPPA * value + 16.0) / 116.0


def xyz_to_lab(xyz: Sequence[float]) -> tuple[float, float, float]:
    fx = _lab_curve(xyz[0] / _D65_WHITE[0])
    fy = _lab_curve(xyz[1] / _D65_WHITE[1])
    fz = _lab_curve(xyz[2] / _D65_WHITE[2])
    return (116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz))


def rgb_to_lab(rgb: Sequence[float]) -> tuple[float, float, float]:
    """8-bit sRGB triples (0..255) to CIE L*a*b* under D65."""
    scaled = [channel / 255.0 for channel in rgb]
    return xyz_to_lab(srgb_to_xyz(scaled))


def ciede2000(
    first: Sequence[float],
    second: Sequence[float],
    *,
    k_l: float = 1.0,
    k_c: float = 1.0,
    k_h: float = 1.0,
) -> float:
    """CIEDE2000 colour difference (Sharma et al. formulation)."""
    l1, a1, b1 = first
    l2, a2, b2 = second
    chroma1 = math.hypot(a1, b1)
    chroma2 = math.hypot(a2, b2)
    mean_chroma = (chroma1 + chroma2) / 2.0
    mean_chroma7 = mean_chroma**7
    g = 0.5 * (1.0 - math.sqrt(mean_chroma7 / (mean_chroma7 + 25.0**7)))
    a1_prime = (1.0 + g) * a1
    a2_prime = (1.0 + g) * a2
    chroma1_prime = math.hypot(a1_prime, b1)
    chroma2_prime = math.hypot(a2_prime, b2)
    hue1_prime = math.degrees(math.atan2(b1, a1_prime)) % 360.0
    hue2_prime = math.degrees(math.atan2(b2, a2_prime)) % 360.0
    delta_l = l2 - l1
    delta_c = chroma2_prime - chroma1_prime
    if chroma1_prime * chroma2_prime == 0.0:
        delta_hue = 0.0
    else:
        delta_hue = hue2_prime - hue1_prime
        if delta_hue > 180.0:
            delta_hue -= 360.0
        elif delta_hue < -180.0:
            delta_hue += 360.0
    delta_h = (
        2.0 * math.sqrt(chroma1_prime * chroma2_prime) * math.sin(math.radians(delta_hue) / 2.0)
    )
    mean_l = (l1 + l2) / 2.0
    mean_c_prime = (chroma1_prime + chroma2_prime) / 2.0
    if chroma1_prime * chroma2_prime == 0.0:
        mean_hue = hue1_prime + hue2_prime
    elif abs(hue1_prime - hue2_prime) <= 180.0:
        mean_hue = (hue1_prime + hue2_prime) / 2.0
    elif hue1_prime + hue2_prime < 360.0:
        mean_hue = (hue1_prime + hue2_prime + 360.0) / 2.0
    else:
        mean_hue = (hue1_prime + hue2_prime - 360.0) / 2.0
    mean_hue_rad = math.radians(mean_hue)
    t_term = (
        1.0
        - 0.17 * math.cos(mean_hue_rad - math.radians(30.0))
        + 0.24 * math.cos(2.0 * mean_hue_rad)
        + 0.32 * math.cos(3.0 * mean_hue_rad + math.radians(6.0))
        - 0.20 * math.cos(4.0 * mean_hue_rad - math.radians(63.0))
    )
    delta_theta = math.radians(30.0) * math.exp(-(((mean_hue - 275.0) / 25.0) ** 2))
    mean_c_prime7 = mean_c_prime**7
    rotation_c = 2.0 * math.sqrt(mean_c_prime7 / (mean_c_prime7 + 25.0**7))
    s_l = 1.0 + (0.015 * (mean_l - 50.0) ** 2) / math.sqrt(20.0 + (mean_l - 50.0) ** 2)
    s_c = 1.0 + 0.045 * mean_c_prime
    s_h = 1.0 + 0.015 * mean_c_prime * t_term
    rotation_t = -math.sin(2.0 * delta_theta) * rotation_c
    term_l = delta_l / (k_l * s_l)
    term_c = delta_c / (k_c * s_c)
    term_h = delta_h / (k_h * s_h)
    return math.sqrt(term_l**2 + term_c**2 + term_h**2 + rotation_t * term_c * term_h)


def mean_rgb(png_bytes: bytes) -> tuple[float, float, float]:
    """Per-channel mean of an 8-bit RGB PNG."""
    image = decode_rgb_png(png_bytes)
    totals = [0.0, 0.0, 0.0]
    count = 0
    for row in image.rgb_rows():
        for index in range(0, len(row), 3):
            totals[0] += row[index]
            totals[1] += row[index + 1]
            totals[2] += row[index + 2]
            count += 1
    if count == 0:
        raise ValueError(
            "PNG has no pixels"
        )  # pragma: no cover - defensive: unreachable by construction
    return (totals[0] / count, totals[1] / count, totals[2] / count)


# --------------------------------------------------------------------------- #
# CHRONOS -- temporal continuity over real PNG frames and a real WAV track
# --------------------------------------------------------------------------- #


class ChronosContinuityAdapter(_NefAdapter):
    """Proves colour continuity, rolling-shutter bound and exact A/V duration."""

    def __init__(self) -> None:
        self.manifest = EngineManifest(
            engine_id="nagar.chronos.continuity.v1",
            family=EngineFamily.TEMPORAL_CONTINUITY,
            engine_version="1.0.0",
            abi_version=ENGINE_ABI_VERSION,
            supported_operations=(OP_CONTINUITY_CHECK,),
            determinism=DeterminismTier.NUMERICAL_BOUNDED,
            supports_preview=True,
            supports_master=True,
            resource_profile=EngineResourceProfile(
                cpu_cores=2,
                ram_mb=1024,
                vram_mb=0,
                disk_mb=512,
                requires_gpu=False,
                requires_network_egress=False,
                estimated_latency_ms=90.0,
                estimated_cost_units=1.0,
                base_failure_risk=0.02,
                quality_mean=0.95,
                quality_std=0.02,
            ),
        )

    def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        parameters = request.parameters
        assets = _input_assets(request)
        frame_indices = [
            require_int(index, "frame_input_indices", minimum=0)
            for index in _sequence(_param(parameters, "frame_input_indices"), "frame_input_indices")
        ]
        audio_index = _param_int(parameters, "audio_input_index")
        boundaries = [
            require_int(index, "boundaries", minimum=0)
            for index in _sequence(parameters.get("boundaries", ()), "boundaries")
        ]
        tau_continuity = _param_float(parameters, "tau_continuity", default=3.0)
        tau_rollingshutter = _param_float(parameters, "tau_rs", default=0.05)
        readout_time = _param_float(parameters, "readout_time_s", default=0.01)
        horizontal_velocity = _param_float(parameters, "horizontal_velocity_px_s", default=0.0)
        if not frame_indices:
            return _failed(request, self.manifest, "no_frames_declared")
        if audio_index >= len(assets) or any(index >= len(assets) for index in frame_indices):
            return _failed(request, self.manifest, "input_index_out_of_range")

        frames = [read_regular_file(assets[index]) for index in frame_indices]
        images = [decode_rgb_png(frame) for frame in frames]
        widths = {image.width for image in images}
        heights = {image.height for image in images}
        if len(widths) != 1 or len(heights) != 1:
            return _failed(request, self.manifest, "frame_dimension_mismatch")
        sensor_height = heights.pop()
        labs = [rgb_to_lab(mean_rgb(frame)) for frame in frames]

        deltas: list[float] = []
        for boundary in boundaries:
            if boundary + 1 >= len(labs):
                return _failed(request, self.manifest, f"boundary_{boundary}_has_no_successor")
            delta = ciede2000(labs[boundary], labs[boundary + 1])
            deltas.append(delta)
            if delta > tau_continuity:
                return _failed(
                    request,
                    self.manifest,
                    f"colour_continuity_violated:boundary_{boundary}:{delta:.6f}",
                )

        shear = abs(horizontal_velocity * readout_time) / sensor_height
        if shear > tau_rollingshutter:
            return _failed(request, self.manifest, f"rolling_shutter_shear_exceeded:{shear:.6f}")

        wav = decode_pcm_wav(read_regular_file(assets[audio_index]))
        video_duration = Fraction(len(frames), 1) / request.timebase.frame_rate
        audio_duration = Fraction(wav.frame_count, wav.sample_rate)
        if video_duration != audio_duration:
            return _failed(
                request,
                self.manifest,
                "duration_mismatch:"
                f"{fraction_to_text(video_duration)}!={fraction_to_text(audio_duration)}",
            )
        expected_samples = request.timebase.exact_audio_sample_count(video_duration)
        if expected_samples != wav.frame_count:
            return _failed(
                request,
                self.manifest,
                f"audio_sample_lock_violated:{wav.frame_count}!={expected_samples}",
            )

        report = {
            "frame_count": len(frames),
            "frame_rate": fraction_to_text(request.timebase.frame_rate),
            "audio_sample_rate_hz": wav.sample_rate,
            "audio_frame_count": wav.frame_count,
            "duration": fraction_to_text(video_duration),
            "boundary_delta_e00": deltas,
            "tau_continuity": tau_continuity,
            "rolling_shutter_shear": shear,
            "tau_rs": tau_rollingshutter,
        }
        return _succeed(
            request,
            self.manifest,
            artifact_name="continuity_report.json",
            artifact_bytes=_json_bytes(report),
            evidence={
                "max_delta_e00": max(deltas) if deltas else 0.0,
                "rolling_shutter_shear": shear,
                "duration": fraction_to_text(video_duration),
                "audio_frame_count": wav.frame_count,
            },
            quality=0.96,
            uncertainty=0.01,
        )


# --------------------------------------------------------------------------- #
# OMEGA -- ITU-R BS.1770-4 loudness, true peak and phase integrity
# --------------------------------------------------------------------------- #


def _biquad(samples: Sequence[float], b: Sequence[float], a: Sequence[float]) -> list[float]:
    """Direct-form-I biquad with zero initial state (deterministic)."""
    output: list[float] = []
    x1 = x2 = y1 = y2 = 0.0
    for value in samples:
        result = b[0] * value + b[1] * x1 + b[2] * x2 - a[1] * y1 - a[2] * y2
        output.append(result)
        x2, x1 = x1, value
        y2, y1 = y1, result
    return output


def k_weighting_coefficients(
    sample_rate: int,
) -> tuple[tuple[tuple[float, float, float], tuple[float, float, float]], ...]:
    """BS.1770-4 K-weighting: high-shelf then high-pass, derived for ``sample_rate``."""
    if sample_rate <= 0:
        raise ValueError("sample_rate must be > 0")
    shelf_f0 = 1681.974450955533
    shelf_gain_db = 3.999843853973347
    shelf_q = 0.7071752369554196
    k = math.tan(math.pi * shelf_f0 / sample_rate)
    vh = 10.0 ** (shelf_gain_db / 20.0)
    vb = math.pow(vh, 0.4996667741545416)
    a0 = 1.0 + k / shelf_q + k * k
    shelf_b = (
        (vh + vb * k / shelf_q + k * k) / a0,
        2.0 * (k * k - vh) / a0,
        (vh - vb * k / shelf_q + k * k) / a0,
    )
    shelf_a = (1.0, 2.0 * (k * k - 1.0) / a0, (1.0 - k / shelf_q + k * k) / a0)
    highpass_f0 = 38.13547087602444
    highpass_q = 0.5003270373238773
    k = math.tan(math.pi * highpass_f0 / sample_rate)
    a0 = 1.0 + k / highpass_q + k * k
    # BS.1770 Table 1 lists this stage with the unity numerator (1, -2, 1) and
    # ``a0 = 1`` — the zero at DC is exact only in that form.  Dividing the
    # numerator by ``a0`` as well (the shelf stage above legitimately is)
    # leaves the curve wrong by a few hundredths of a LU: measured against the
    # engine at 48 kHz and 44.1 kHz the gap was 0.0433 and 0.0471 LU.  Pinned
    # by tests/unit/creative/federation/test_loudness_pair.py.
    highpass_b = (1.0, -2.0, 1.0)
    highpass_a = (1.0, 2.0 * (k * k - 1.0) / a0, (1.0 - k / highpass_q + k * k) / a0)
    return ((shelf_b, shelf_a), (highpass_b, highpass_a))


def bs1770_loudness(channels: Sequence[Sequence[float]], sample_rate: int) -> tuple[float, float]:
    """Gated integrated loudness in LUFS and the gated mean square that produced it."""
    if not channels:
        raise ValueError("at least one channel is required")
    if any(len(channel) != len(channels[0]) for channel in channels):
        raise ValueError("every channel must have the same length")
    length = len(channels[0])
    if length == 0:
        raise ValueError("empty audio cannot be measured")
    bands = k_weighting_coefficients(sample_rate)
    weighted: list[list[float]] = []
    for channel in channels:
        signal = [float(value) for value in channel]
        for b, a in bands:
            signal = _biquad(signal, b, a)
        weighted.append(signal)
    energy = [
        neumaier_sum(weighted[channel][index] ** 2 for channel in range(len(weighted)))
        for index in range(length)
    ]
    block = max(1, int(round(0.4 * sample_rate)))
    hop = max(1, int(round(0.1 * sample_rate)))
    if block > length:
        block = length
        hop = length
    blocks: list[float] = []
    start = 0
    while start + block <= length:
        blocks.append(neumaier_sum(energy[start : start + block]) / block)
        start += hop
    if not blocks:
        raise ValueError(
            "audio is shorter than one gating block"
        )  # pragma: no cover - defensive: unreachable by construction
    absolute = [value for value in blocks if -0.691 + 10.0 * math.log10(max(value, 1e-30)) > -70.0]
    if not absolute:
        raise ValueError("audio is silent below the BS.1770 absolute gate")
    ungated = neumaier_sum(absolute) / len(absolute)
    relative_threshold = -0.691 + 10.0 * math.log10(ungated) - 10.0
    gated = [
        value
        for value in absolute
        if -0.691 + 10.0 * math.log10(max(value, 1e-30)) > relative_threshold
    ]
    mean_square = neumaier_sum(gated) / len(gated)
    return -0.691 + 10.0 * math.log10(mean_square), mean_square


def _sinc(value: float) -> float:
    if value == 0.0:
        return 1.0
    return math.sin(math.pi * value) / (math.pi * value)


def _windowed_sinc_sample(
    samples: Sequence[float], position: float, *, half_width: int = 4
) -> float:
    """Hann-windowed sinc interpolation at a fractional sample position."""
    base = int(math.floor(position))
    total = 0.0
    for offset in range(-half_width + 1, half_width + 1):
        index = base + offset
        if 0 <= index < len(samples):
            distance = position - index
            window = 0.5 * (1.0 + math.cos(math.pi * distance / half_width))
            total += samples[index] * window * _sinc(distance)
    return total


def true_peak_dbtp(
    channels: Sequence[Sequence[float]], *, phases: int = 4, half_width: int = 4
) -> float:
    """4x oversampled (windowed-sinc) true peak in dBTP relative to full scale."""
    if phases < 2:
        raise ValueError("at least 2 inter-sample phases are required")
    peak = 0.0
    for channel in channels:
        for value in channel:
            peak = max(peak, abs(value))
    if peak == 0.0:
        return -math.inf
    threshold = peak * 0.5
    for channel in channels:
        for index, value in enumerate(channel):
            if abs(value) < threshold:
                continue
            for phase in range(1, phases):
                interpolated = _windowed_sinc_sample(
                    channel, index + phase / phases, half_width=half_width
                )
                peak = max(peak, abs(interpolated))
    return 20.0 * math.log10(peak) if peak > 0.0 else -math.inf


def stereo_phase_correlation(channels: Sequence[Sequence[float]]) -> float:
    """``rho_LR`` in ``[-1, 1]``; mono material is perfectly correlated."""
    if len(channels) < 2:
        return 1.0
    left, right = channels[0], channels[1]
    numerator = neumaier_sum(a * b for a, b in zip(left, right, strict=True))
    left_energy = neumaier_sum(value * value for value in left)
    right_energy = neumaier_sum(value * value for value in right)
    denominator = math.sqrt(left_energy * right_energy)
    if denominator == 0.0:
        return 1.0
    return _clip(numerator / denominator, -1.0, 1.0)


def loudness_quantization_uncertainty(
    mean_square: float, sample_count: int, *, bits: int = 16
) -> tuple[float, float]:
    """Level-dependent quantization variance and its first-order dB image.

    ``u^2(M) = q^2 M / (3N) + q^4 / (180N)`` with ``q = 2^-(B-1)``.
    """
    if mean_square <= 0.0:
        raise ValueError("mean square must be > 0")
    if sample_count <= 0:
        raise ValueError("sample_count must be > 0")
    if bits <= 1:
        raise ValueError("bits must be > 1")
    q = 2.0 ** -(bits - 1)
    variance = q * q * mean_square / (3.0 * sample_count) + q**4 / (180.0 * sample_count)
    standard = math.sqrt(variance)
    return standard, (10.0 / math.log(10.0)) * standard / mean_square


def mastering_violations(
    *,
    achieved_lufs: float,
    target_lufs: float,
    tolerance_lu: float,
    true_peak_dbtp: float,
    ceiling_dbtp: float,
) -> tuple[str, ...]:
    """Postconditions a mastered track must satisfy, as machine-readable reasons.

    The gain limiter satisfies both by construction; this function is the single
    place the two laws are expressed, so the guard can be unit-tested directly
    instead of hiding behind an unreachable in-line branch.
    """
    violations: list[str] = []
    if abs(achieved_lufs - target_lufs) > tolerance_lu:
        violations.append(f"loudness_target_unreachable:{achieved_lufs:.3f}!={target_lufs:.3f}")
    if true_peak_dbtp > ceiling_dbtp:
        violations.append(f"true_peak_ceiling_exceeded:{true_peak_dbtp:.3f}>{ceiling_dbtp:.3f}")
    return tuple(violations)


class OmegaAcousticsAdapter(_NefAdapter):
    """Masters a real 16-bit PCM WAV to a loudness target without clipping."""

    def __init__(self) -> None:
        self.manifest = EngineManifest(
            engine_id="nagar.omega.acoustics.v1",
            family=EngineFamily.AUDIO_ACOUSTICS,
            engine_version="1.0.0",
            abi_version=ENGINE_ABI_VERSION,
            supported_operations=(OP_AUDIO_MASTER,),
            determinism=DeterminismTier.NUMERICAL_BOUNDED,
            supports_preview=True,
            supports_master=True,
            resource_profile=EngineResourceProfile(
                cpu_cores=2,
                ram_mb=1024,
                vram_mb=0,
                disk_mb=256,
                requires_gpu=False,
                requires_network_egress=False,
                estimated_latency_ms=150.0,
                estimated_cost_units=1.2,
                base_failure_risk=0.02,
                quality_mean=0.97,
                quality_std=0.01,
            ),
        )

    def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        parameters = request.parameters
        assets = _input_assets(request)
        audio_index = _param_int(parameters, "audio_input_index", default=0)
        target_lufs = _param_float(parameters, "target_lufs", default=-16.0)
        tolerance_lu = _param_float(parameters, "tolerance_lu", default=0.1)
        tau_phase = _param_float(parameters, "tau_phase", default=0.2)
        ceiling_dbtp = _param_float(parameters, "true_peak_ceiling_dbtp", default=-1.0)
        if audio_index >= len(assets):
            return _failed(request, self.manifest, "audio_input_index_out_of_range")

        wav = decode_pcm_wav(read_regular_file(assets[audio_index]))
        if not 1 <= wav.channels <= 2:
            return _failed(request, self.manifest, f"unsupported_channel_count:{wav.channels}")
        raw = [wav.channel_samples(channel) for channel in range(wav.channels)]
        channels = [[value / 32768.0 for value in channel] for channel in raw]
        sample_count = wav.frame_count * wav.channels

        try:
            measured_lufs, mean_square = bs1770_loudness(channels, wav.sample_rate)
        except ValueError as exc:
            return _failed(request, self.manifest, f"loudness_measurement_failed:{exc}")
        _, loudness_uncertainty = loudness_quantization_uncertainty(
            mean_square, sample_count, bits=wav.sample_width * 8
        )
        phase = stereo_phase_correlation(channels)
        if phase < tau_phase:
            return _failed(
                request, self.manifest, f"stereo_phase_correlation_below_tau:{phase:.4f}"
            )
        input_true_peak = true_peak_dbtp(channels)
        if math.isinf(input_true_peak):
            return _failed(request, self.manifest, "audio_is_silent")

        gain_db = target_lufs - measured_lufs
        limited = ceiling_dbtp - input_true_peak
        gain_db = min(gain_db, limited)
        quantized: list[int] = []
        mastered: list[list[float]] = []
        final_lufs = measured_lufs
        for _attempt in range(6):
            gain = 10.0 ** (gain_db / 20.0)
            quantized = []
            mastered = []
            for channel in channels:
                scaled = [int(round(_clip(value * gain, -1.0, 1.0) * 32767.0)) for value in channel]
                mastered.append([value / 32768.0 for value in scaled])
                quantized.extend(scaled)
            final_lufs, _ = bs1770_loudness(mastered, wav.sample_rate)
            error = target_lufs - final_lufs
            if abs(error) <= 0.01:
                break
            candidate_gain = gain_db + error
            if input_true_peak + candidate_gain > ceiling_dbtp:
                break
            gain_db = candidate_gain

        output_true_peak = true_peak_dbtp(mastered)
        violations = mastering_violations(
            achieved_lufs=final_lufs,
            target_lufs=target_lufs,
            tolerance_lu=tolerance_lu,
            true_peak_dbtp=output_true_peak,
            ceiling_dbtp=ceiling_dbtp,
        )
        if violations:
            return _failed(request, self.manifest, "+".join(violations))
        output_phase = stereo_phase_correlation(mastered)
        if output_phase < tau_phase:
            return _failed(request, self.manifest, f"mastered_phase_below_tau:{output_phase:.4f}")

        artifact = encode_pcm_wav(
            quantized, sample_rate=wav.sample_rate, channels=wav.channels, sample_width=2
        )
        return _succeed(
            request,
            self.manifest,
            artifact_name="mastered.wav",
            artifact_bytes=artifact,
            evidence={
                "measured_lufs_before": measured_lufs,
                "measured_lufs_after": final_lufs,
                "target_lufs": target_lufs,
                "gain_db": gain_db,
                "true_peak_dbtp": output_true_peak,
                "true_peak_ceiling_dbtp": ceiling_dbtp,
                "phase_correlation": output_phase,
                "loudness_uncertainty_lu": loudness_uncertainty,
                "sample_rate_hz": wav.sample_rate,
                "channel_count": wav.channels,
                "frame_count": wav.frame_count,
                "duration": fraction_to_text(Fraction(wav.frame_count, wav.sample_rate)),
            },
            quality=0.98,
            uncertainty=loudness_uncertainty,
        )


# --------------------------------------------------------------------------- #
# VERITAS -- the physics court with GUM uncertainty propagation
# --------------------------------------------------------------------------- #


def gum_first_order(
    measurement: Sequence[float], covariance: Sequence[Sequence[float]], jacobian: Sequence[float]
) -> tuple[float, float]:
    """``y = J x`` and ``u_c^2 = J Sigma J^T`` after the full PSD proof."""
    validate_psd_matrix(covariance)
    if len(jacobian) != len(measurement) or len(covariance) != len(measurement):
        raise ValueError("measurement, covariance and jacobian dimensions disagree")
    estimate = neumaier_sum(jacobian[i] * measurement[i] for i in range(len(measurement)))
    scaled = [
        neumaier_sum(jacobian[i] * covariance[i][j] for i in range(len(measurement)))
        for j in range(len(measurement))
    ]
    variance = neumaier_sum(scaled[j] * jacobian[j] for j in range(len(measurement)))
    if variance < 0.0:
        raise ValueError(
            "combined variance is negative"
        )  # pragma: no cover - defensive: unreachable by construction
    return estimate, math.sqrt(variance)


def tri_state_verdict(estimate: float, expanded_uncertainty: float, threshold: float) -> str:
    """``PASS`` / ``VIOLATED`` / ``UNOBSERVED`` from ``[y-U, y+U]`` against ``tau``."""
    if estimate + expanded_uncertainty <= threshold:
        return VerificationEpistemicState.PASS.value
    if estimate - expanded_uncertainty > threshold:
        return VerificationEpistemicState.VIOLATED.value
    return VerificationEpistemicState.UNOBSERVED.value


class VeritasPhysicsCourtAdapter(_NefAdapter):
    """Evaluates falsifiable physical laws and abstains when evidence is thin."""

    def __init__(self) -> None:
        self.manifest = EngineManifest(
            engine_id="nagar.veritas.court.v1",
            family=EngineFamily.VERIFICATION_TRUST,
            engine_version="1.0.0",
            abi_version=ENGINE_ABI_VERSION,
            supported_operations=(OP_PHYSICS_AUDIT,),
            determinism=DeterminismTier.NUMERICAL_BOUNDED,
            supports_preview=True,
            supports_master=True,
            resource_profile=EngineResourceProfile(
                cpu_cores=2,
                ram_mb=512,
                vram_mb=0,
                disk_mb=128,
                requires_gpu=False,
                requires_network_egress=False,
                estimated_latency_ms=50.0,
                estimated_cost_units=0.6,
                base_failure_risk=0.01,
                quality_mean=0.97,
                quality_std=0.01,
            ),
        )

    def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        parameters = request.parameters
        raw_laws = parameters.get("laws")
        if raw_laws is None:
            laws: list[dict[str, object]] = [
                {
                    "law_id": str(parameters.get("law_id", "declared_residual")),
                    "measurement": parameters.get("measurement"),
                    "covariance": parameters.get("covariance"),
                    "jacobian": parameters.get("jacobian"),
                    "threshold": parameters.get("threshold"),
                    "k": parameters.get("k", 2.0),
                }
            ]
        else:
            laws = [
                dict(_one(raw, f"laws[{index}]"))
                for index, raw in enumerate(_sequence(raw_laws, "laws"))
            ]
        if not laws:
            return _failed(request, self.manifest, "no_laws_declared")

        findings: list[dict[str, object]] = []
        overall = VerificationEpistemicState.PASS
        for index, law in enumerate(laws):
            law_id = require_str(law.get("law_id", f"law_{index}"), "law_id")
            measurement = _float_row(law.get("measurement"), f"{law_id}.measurement")
            covariance = _float_matrix(law.get("covariance"), f"{law_id}.covariance")
            jacobian = _float_row(law.get("jacobian"), f"{law_id}.jacobian")
            threshold = require_float(law.get("threshold"), f"{law_id}.threshold")
            coverage = require_float(law.get("k", 2.0), f"{law_id}.k", minimum=0.0)
            estimate, standard = gum_first_order(measurement, covariance, jacobian)
            expanded = coverage * standard
            state = tri_state_verdict(estimate, expanded, threshold)
            findings.append(
                {
                    "law_id": law_id,
                    "estimate": estimate,
                    "standard_uncertainty": standard,
                    "expanded_uncertainty": expanded,
                    "coverage_factor": coverage,
                    "threshold": threshold,
                    "state": state,
                }
            )
            if state == VerificationEpistemicState.VIOLATED.value:
                overall = VerificationEpistemicState.VIOLATED
            elif state == VerificationEpistemicState.UNOBSERVED.value and (
                overall is VerificationEpistemicState.PASS
            ):
                overall = VerificationEpistemicState.UNOBSERVED

        if overall is VerificationEpistemicState.VIOLATED:
            return _failed(
                request,
                self.manifest,
                "physics_law_violated:"
                + ",".join(
                    str(item["law_id"])
                    for item in findings
                    if item["state"] == VerificationEpistemicState.VIOLATED.value
                ),
            )
        report = {
            "revision_id": request.base_revision_id,
            "verdict": overall.value,
            "laws": findings,
        }
        return _succeed(
            request,
            self.manifest,
            artifact_name="physics_verdict.json",
            artifact_bytes=_json_bytes(report),
            evidence={"verdict": overall.value, "law_count": len(findings), "laws": findings},
            verdict=overall,
            quality=0.97,
            uncertainty=0.01,
        )


# --------------------------------------------------------------------------- #
# PROMETHEUS -- PSNR governance and RFC 6962 provenance
# --------------------------------------------------------------------------- #


def psnr_db(reference: bytes, candidate: bytes) -> float:
    """``10 log10(MAX^2 / MSE)`` over 8-bit RGB samples; identical images are +inf."""
    left = decode_rgb_png(reference)
    right = decode_rgb_png(candidate)
    if (left.width, left.height) != (right.width, right.height):
        raise ValueError("PSNR requires identical image dimensions")
    squared_error = 0
    count = 0
    for left_row, right_row in zip(left.rgb_rows(), right.rgb_rows(), strict=True):
        for first, second in zip(left_row, right_row, strict=True):
            squared_error += (first - second) ** 2
            count += 1
    if count == 0:
        raise ValueError(
            "PSNR requires at least one sample"
        )  # pragma: no cover - defensive: unreachable by construction
    if squared_error == 0:
        return math.inf
    mean_squared_error = squared_error / count
    return 10.0 * math.log10((255.0**2) / mean_squared_error)


class PrometheusGovernanceAdapter(_NefAdapter):
    """Quarantines artifacts that fail PSNR and seals the rest under a Merkle root."""

    def __init__(self) -> None:
        self.manifest = EngineManifest(
            engine_id="nagar.prometheus.governance.v1",
            family=EngineFamily.VERIFICATION_TRUST,
            engine_version="1.0.0",
            abi_version=ENGINE_ABI_VERSION,
            supported_operations=(OP_GOVERNANCE_SEAL,),
            determinism=DeterminismTier.BIT_EXACT,
            supports_preview=True,
            supports_master=True,
            resource_profile=EngineResourceProfile(
                cpu_cores=2,
                ram_mb=512,
                vram_mb=0,
                disk_mb=128,
                requires_gpu=False,
                requires_network_egress=False,
                estimated_latency_ms=70.0,
                estimated_cost_units=0.7,
                base_failure_risk=0.01,
                quality_mean=0.98,
                quality_std=0.01,
            ),
        )

    def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        parameters = request.parameters
        assets = _input_assets(request)
        pairs = _sequence(_param(parameters, "pairs"), "pairs")
        if not pairs:
            return _failed(request, self.manifest, "no_artifact_pairs_declared")

        table: list[dict[str, object]] = []
        quarantined: list[int] = []
        for index, raw in enumerate(pairs):
            entry = _one(raw, f"pairs[{index}]")
            reference_index = require_int(
                _param(entry, "reference_index"), "reference_index", minimum=0
            )
            candidate_index = require_int(
                _param(entry, "candidate_index"), "candidate_index", minimum=0
            )
            minimum_psnr = require_float(entry.get("min_psnr_db", 30.0), "min_psnr_db", minimum=0.0)
            if max(reference_index, candidate_index) >= len(assets):
                return _failed(request, self.manifest, f"pair_{index}_index_out_of_range")
            value = psnr_db(
                read_regular_file(assets[reference_index]),
                read_regular_file(assets[candidate_index]),
            )
            failed = value < minimum_psnr
            if failed:
                quarantined.append(candidate_index)
            table.append(
                {
                    "pair_index": index,
                    "reference_digest": request.input_asset_digests[reference_index],
                    "candidate_digest": request.input_asset_digests[candidate_index],
                    "psnr_db": None if math.isinf(value) else value,
                    "min_psnr_db": minimum_psnr,
                    "quarantined": failed,
                }
            )

        leaves = [read_regular_file(asset) for asset in sorted(assets, key=lambda item: str(item))]
        merkle_root = rfc6962_merkle_root(leaves)
        if quarantined:
            return _failed(
                request,
                self.manifest,
                "psnr_below_threshold:" + ",".join(str(item) for item in quarantined),
            )
        report = {
            "revision_id": request.base_revision_id,
            "merkle_root": merkle_root,
            "leaf_count": len(leaves),
            "pairs": table,
            "quarantined_indices": quarantined,
        }
        return _succeed(
            request,
            self.manifest,
            artifact_name="governance_report.json",
            artifact_bytes=_json_bytes(report),
            evidence={
                "merkle_root": merkle_root,
                "leaf_count": len(leaves),
                "pair_count": len(table),
            },
            quality=0.99,
            uncertainty=0.0,
        )


# --------------------------------------------------------------------------- #
# Operational packs (7 federated adapters)
# --------------------------------------------------------------------------- #


def _srt_timestamp(seconds: Fraction) -> str:
    """SRT ``HH:MM:SS,mmm`` from exact rational seconds (deterministic rounding)."""
    exact = require_exact_fraction(seconds, "seconds")
    if exact < 0:
        raise ValueError("timestamps must be >= 0")
    total_ms = int((exact * 1000 * 2 + 1) // 2)
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d},{milliseconds:03d}"


def _ass_timestamp(seconds: Fraction) -> str:
    """ASS ``H:MM:SS.cc`` (centisecond resolution) from exact rational seconds."""
    exact = require_exact_fraction(seconds, "seconds")
    total_cs = int((exact * 100 * 2 + 1) // 2)
    hours, remainder = divmod(total_cs, 360_000)
    minutes, remainder = divmod(remainder, 6000)
    whole_seconds, centiseconds = divmod(remainder, 100)
    return f"{hours:d}:{minutes:02d}:{whole_seconds:02d}.{centiseconds:02d}"


class OperationalPackFederationAdapter(_NefAdapter):
    """One federated adapter per operational pack, with fail-closed kernels."""

    def __init__(self, pack: str) -> None:
        if pack not in PACK_SPECS:
            raise ValueError(f"unknown operational pack {pack!r}")
        operation_id, kernels = PACK_SPECS[pack]
        self.pack = pack
        self.manifest = EngineManifest(
            engine_id=f"nagar.pack.{pack.lower()}.v1",
            family=EngineFamily.OPERATIONAL_PACK,
            engine_version="1.0.0",
            abi_version=ENGINE_ABI_VERSION,
            supported_operations=(operation_id,),
            determinism=DeterminismTier.BIT_EXACT
            if not kernels
            else DeterminismTier.NUMERICAL_BOUNDED,
            supports_preview=True,
            supports_master=True,
            resource_profile=EngineResourceProfile(
                cpu_cores=2,
                ram_mb=384,
                vram_mb=0 if not kernels else 4096,
                disk_mb=256,
                requires_gpu=False,
                requires_network_egress=False,
                estimated_latency_ms=30.0,
                estimated_cost_units=0.4,
                base_failure_risk=0.01,
                quality_mean=0.9,
                quality_std=0.03,
            ),
            required_kernels=kernels,
        )

    def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        injected = frozenset(
            require_str(kernel, "injected_kernels")
            for kernel in _sequence(request.parameters.get("injected_kernels", ()), "kernels")
        )
        missing = tuple(
            kernel for kernel in self.manifest.required_kernels if kernel not in injected
        )
        if missing:
            return _blocked(request, self.manifest, "missing_required_kernel:" + ",".join(missing))
        handler = {
            "EDIT": self._edit,
            "CAPTION": self._caption,
            "DELIVERY": self._delivery,
            "MOTION": self._motion,
            "SLIDESHOW": self._slideshow,
        }.get(self.pack)
        if handler is None:
            return _blocked(request, self.manifest, f"pack_kernel_not_enabled:{self.pack}")
        return handler(request)

    def _edit(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        raw_clips = _sequence(_param(request.parameters, "clips"), "clips")
        if not raw_clips:
            return _failed(request, self.manifest, "no_clips_declared")
        known = set(request.input_asset_digests)
        edits: list[dict[str, object]] = []
        total = Fraction(0)
        for index, raw in enumerate(raw_clips):
            entry = _one(raw, f"clips[{index}]")
            clip_id = require_str(_param(entry, "clip_id"), "clip_id")
            source = require_str(_param(entry, "source_digest"), "source_digest")
            if source not in known:
                return _failed(request, self.manifest, f"clip_{clip_id}_source_not_bound")
            start = _exact(_param(entry, "in"), f"clips[{index}].in")
            end = _exact(_param(entry, "out"), f"clips[{index}].out")
            if end <= start:
                return _failed(request, self.manifest, f"clip_{clip_id}_empty_or_negative")
            edits.append(
                {
                    "clip_id": clip_id,
                    "source_digest": source,
                    "in": fraction_to_text(start),
                    "out": fraction_to_text(end),
                    "duration": fraction_to_text(end - start),
                }
            )
            total += end - start
        edl = {
            "revision_id": request.base_revision_id,
            "clips": edits,
            "total_duration": fraction_to_text(total),
        }
        return _succeed(
            request,
            self.manifest,
            artifact_name="edit_decision_list.json",
            artifact_bytes=_json_bytes(edl),
            evidence={"clip_count": len(edits), "total_duration": fraction_to_text(total)},
            quality=0.95,
            uncertainty=0.0,
        )

    def _caption(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        raw_cues = _sequence(_param(request.parameters, "cues"), "cues")
        if not raw_cues:
            return _failed(request, self.manifest, "no_cues_declared")
        style = require_str(request.parameters.get("format", "srt"), "format")
        if style not in ("srt", "ass"):
            return _failed(request, self.manifest, f"unsupported_caption_format:{style}")
        cues: list[tuple[Fraction, Fraction, str]] = []
        for index, raw in enumerate(raw_cues):
            entry = _one(raw, f"cues[{index}]")
            start = _exact(_param(entry, "start"), f"cues[{index}].start")
            end = _exact(_param(entry, "end"), f"cues[{index}].end")
            text = require_str(_param(entry, "text"), f"cues[{index}].text")
            if end <= start:
                return _failed(request, self.manifest, f"cue_{index}_non_positive_duration")
            if cues and start < cues[-1][1]:
                return _failed(request, self.manifest, f"cue_{index}_overlaps_previous")
            cues.append((start, end, text))
        if style == "srt":
            lines: list[str] = []
            for index, (start, end, text) in enumerate(cues, start=1):
                lines.append(str(index))
                lines.append(f"{_srt_timestamp(start)} --> {_srt_timestamp(end)}")
                lines.append(text)
                lines.append("")
            artifact = "\n".join(lines).encode("utf-8")
            name = "captions.srt"
        else:
            header = (
                "\ufeff[Script Info]\n"
                "ScriptType: v4.00+\n"
                "PlayResX: 1920\n"
                "PlayResY: 1080\n\n"
                "[Events]\n"
                "Format: Layer, Start, End, Style, Text\n"
            )
            events = [
                f"Dialogue: 0,{_ass_timestamp(start)},{_ass_timestamp(end)},Default,{text}"
                for start, end, text in cues
            ]
            artifact = (header + "\n".join(events) + "\n").encode("utf-8")
            name = "captions.ass"
        return _succeed(
            request,
            self.manifest,
            artifact_name=name,
            artifact_bytes=artifact,
            evidence={
                "cue_count": len(cues),
                "format": style,
                "total_caption_seconds": fraction_to_text(
                    sum((end - start for start, end, _ in cues), Fraction(0))
                ),
            },
            quality=0.94,
            uncertainty=0.0,
        )

    def _delivery(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        assets = _input_assets(request)
        master_index = _param_int(request.parameters, "master_input_index", default=0)
        timeline_name = require_str(
            request.parameters.get("timeline_name", "nexus-master"), "timeline_name"
        )
        if master_index >= len(assets):
            return _failed(request, self.manifest, "master_input_index_out_of_range")
        master = assets[master_index]
        master_digest = request.input_asset_digests[master_index]
        otio: dict[str, object] = {
            "OTIO_SCHEMA": "Timeline.1",
            "name": timeline_name,
            "metadata": {
                "revision_id": request.base_revision_id,
                "master_digest": master_digest,
                "master_size_bytes": master.stat().st_size,
            },
            "tracks": {
                "OTIO_SCHEMA": "Stack.1",
                "name": "tracks",
                "children": [
                    {
                        "OTIO_SCHEMA": "Track.1",
                        "name": "V1",
                        "kind": "Video",
                        "children": [],
                    }
                ],
            },
        }
        declared_duration = request.parameters.get("duration")
        if declared_duration is not None:
            duration_text = require_str(declared_duration, "duration")
            fraction_from_text(duration_text)
            otio["duration"] = duration_text
        return _succeed(
            request,
            self.manifest,
            artifact_name="delivery.otio.json",
            artifact_bytes=_json_bytes(otio),
            evidence={
                "master_digest": master_digest,
                "master_size_bytes": master.stat().st_size,
                "timeline_name": timeline_name,
            },
            quality=0.96,
            uncertainty=0.0,
        )

    def _motion(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        raw_keyframes = _sequence(_param(request.parameters, "keyframes"), "keyframes")
        samples = _param_int(request.parameters, "samples", default=16)
        if len(raw_keyframes) < 2:
            return _failed(request, self.manifest, "motion_needs_two_keyframes")
        keyframes: list[tuple[Fraction, float]] = []
        for index, raw in enumerate(raw_keyframes):
            entry = _one(raw, f"keyframes[{index}]")
            time = _exact(_param(entry, "t"), f"keyframes[{index}].t")
            value = require_float(_param(entry, "value"), f"keyframes[{index}].value")
            if keyframes and time <= keyframes[-1][0]:
                return _failed(request, self.manifest, f"keyframe_{index}_not_monotonic")
            keyframes.append((time, value))
        path: list[dict[str, object]] = []
        for sample_index in range(samples + 1):
            position = keyframes[0][0] + (keyframes[-1][0] - keyframes[0][0]) * Fraction(
                sample_index, samples
            )
            segment = 0
            while segment + 1 < len(keyframes) - 1 and keyframes[segment + 1][0] < position:
                segment += 1
            left_time, left_value = keyframes[segment]
            right_time, right_value = keyframes[segment + 1]
            span = right_time - left_time
            ratio = float((position - left_time) / span)
            path.append(
                {
                    "t": fraction_to_text(position),
                    "value": left_value + (right_value - left_value) * ratio,
                }
            )
        return _succeed(
            request,
            self.manifest,
            artifact_name="motion_path.json",
            artifact_bytes=_json_bytes({"samples": path}),
            evidence={"sample_count": len(path)},
            quality=0.93,
            uncertainty=0.0,
        )

    def _slideshow(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        raw_slides = _sequence(_param(request.parameters, "slides"), "slides")
        if not raw_slides:
            return _failed(request, self.manifest, "no_slides_declared")
        known = set(request.input_asset_digests)
        timeline: list[dict[str, object]] = []
        cursor = Fraction(0)
        for index, raw in enumerate(raw_slides):
            entry = _one(raw, f"slides[{index}]")
            digest = require_str(_param(entry, "asset_digest"), "asset_digest")
            if digest not in known:
                return _failed(request, self.manifest, f"slide_{index}_asset_not_bound")
            duration = _exact(_param(entry, "duration"), f"slides[{index}].duration")
            if duration <= 0:
                return _failed(request, self.manifest, f"slide_{index}_non_positive_duration")
            timeline.append(
                {
                    "asset_digest": digest,
                    "start": fraction_to_text(cursor),
                    "end": fraction_to_text(cursor + duration),
                    "duration": fraction_to_text(duration),
                }
            )
            cursor += duration
        return _succeed(
            request,
            self.manifest,
            artifact_name="slideshow_timeline.json",
            artifact_bytes=_json_bytes({"slides": timeline, "total": fraction_to_text(cursor)}),
            evidence={"slide_count": len(timeline), "total": fraction_to_text(cursor)},
            quality=0.92,
            uncertainty=0.0,
        )


# --------------------------------------------------------------------------- #
# The fleet
# --------------------------------------------------------------------------- #


def build_engine_fleet() -> tuple[EngineAdapter, ...]:
    """Every shipped engine: 8 flagship adapters plus the 7 operational packs."""
    return (
        AethelDirectorAdapter(),
        TitanPassCompilerAdapter(),
        AtlasEnvironmentAdapter(),
        MorpheusIdentityAdapter(),
        ChronosContinuityAdapter(),
        OmegaAcousticsAdapter(),
        VeritasPhysicsCourtAdapter(),
        PrometheusGovernanceAdapter(),
        *(OperationalPackFederationAdapter(pack) for pack in PACK_SPECS),
    )
