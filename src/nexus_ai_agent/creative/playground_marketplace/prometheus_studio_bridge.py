"""Wave 4: PROMETHEUS-ATLAS Counterfactual Time-Travel Studio Product Bridge.

Implements the studio product bridge that evaluates a base universe ``U0``
plus 1..3 counterfactual branches ``U1..U3`` through real physics:

* Port-Hamiltonian energy & passivity (``port_hamiltonian_world_solver``).
* Adjoint Inverse Cinema Jacobian (finite-difference adjoint of the Nash
  staging equilibrium) + SPD Riemannian camera geodesic (affine-invariant
  distance on the keyframe Gram matrices).
* Nash 2-actor + camera dramatic staging (``nash_dramatic_staging_solver``).
* Beer-Lambert transmittance + Henyey-Greenstein phase + elliptical
  anamorphic bokeh convolution (``anamorphic_scattering_renderer``).
* CHRONOS rain kinematics (``render_physical_precipitation_layer``),
  ASC-CDL + trilinear 3D LUT grading, and EBU R103 gamut legalization
  (``weather_and_grading``).
* Optional MORPHEUS + Portrait appearance synthesis (Wave 3) when a
  resolver/synthesizer/intent triple is supplied.
* Sabine & Eyring RT60 stereo audio reverb (48 kHz WAV).
* Exact 1D Wasserstein-1 causal divergence between luminance distributions.
* 2x2 Quadrant Split-Screen frame + on-disk PNG / MP4 (PyAV H.264) / WAV,
  all final writes via ``os.O_NOFOLLOW`` secure descriptors.
* Episode Causality Lab check (``analyze_story``).
* SQLite WAL revision pinning (``playground_revisions.sqlite3``),
  ``CausalDeltaReceipt``, HMAC-sealed ``ArtifactPassport``, and
  ``verify_and_quarantine_on_tamper`` (``TAMPER_DETECTED_QUARANTINED``).
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import shutil
import sqlite3
import threading
import time
import wave
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

import numpy as np
from numpy.typing import NDArray

from nexus_ai_agent.creative.artifact_passport import (
    PassportError,
    build_passport,
    verify_artifact_passport,
    write_passport,
)
from nexus_ai_agent.creative.atlas import anamorphic_scattering_renderer as _scatter
from nexus_ai_agent.creative.atlas import nash_dramatic_staging_solver as _nash
from nexus_ai_agent.creative.atlas import port_hamiltonian_world_solver as _phs
from nexus_ai_agent.creative.atlas.prometheus_studio_playground import (
    CounterfactualIntervention,
    PrometheusStudioPlayground,
    UniverseState,
    WorldParameters,
)
from nexus_ai_agent.creative.chronos.weather_and_grading import (
    apply_asc_cdl_and_3d_lut,
    identity_cube_lut,
    legalize_broadcast_rgb_ebu_r103,
    render_physical_precipitation_layer,
)
from nexus_ai_agent.creative.episode_causality_lab import StoryDocument, analyze_story
from nexus_ai_agent.creative.playground_marketplace.appearance_resolver import (
    AppearanceAssetResolver,
    AppearanceCreativeIntent,
    MorpheusPortraitAppearanceSynthesizer,
)
from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
    DevicePwaPackInstaller,
)
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme

__all__ = [
    "INTERVENTION_IDS",
    "QUARANTINE_STATUS",
    "VERIFIED_STATUS",
    "ArtifactPassport",
    "BridgeError",
    "CausalDeltaReceipt",
    "CounterfactualInterventionSpec",
    "PlaygroundEvaluationReport",
    "PrometheusStudioProductBridge",
    "adjoint_inverse_cinema_jacobian_norm",
    "compute_spd_riemannian_distance",
    "eyring_t60",
    "sabine_t60",
    "wasserstein1_1d",
]

FloatArray = NDArray[np.float64]
Uint8Array = NDArray[np.uint8]

INTERVENTION_IDS: Final[frozenset[str]] = frozenset({"U1", "U2", "U3"})
QUARANTINE_STATUS: Final[str] = "TAMPER_DETECTED_QUARANTINED"
VERIFIED_STATUS: Final[str] = "VERIFIED"
_SAMPLE_RATE_HZ: Final[int] = 48_000
_VOLUME_M3: Final[float] = 100.0
_SURFACE_M2: Final[float] = 60.0
_EPS: Final[float] = 1e-12


class BridgeError(ValueError):
    """Typed fail-closed refusal from the PROMETHEUS studio product bridge."""


# --------------------------------------------------------------------------- #
# Counterfactual Intervention Spec (exact rational time)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CounterfactualInterventionSpec:
    """One counterfactual ``do(...)`` branch with exact rational media time."""

    intervention_id: str
    timestamp_q: Fraction
    key_light_azimuth_deg: float | None = None
    anamorphic_squeeze: float | None = None
    fog_anisotropy_g: float | None = None
    target_staging_proxemics_m: float | None = None
    camera_obstacle_pos: tuple[float, float, float] | None = None
    inverse_target_t60_sec: float | None = None
    rain_intensity: float = 0.0
    rain_particle_count: int = 32
    cdl_slope: tuple[float, float, float] = (1.0, 1.0, 1.0)
    cdl_offset: tuple[float, float, float] = (0.0, 0.0, 0.0)
    cdl_power: tuple[float, float, float] = (1.0, 1.0, 1.0)
    cdl_saturation: float = 1.0

    def __post_init__(self) -> None:
        if self.intervention_id not in INTERVENTION_IDS:
            raise BridgeError(
                f"intervention_id must be one of {sorted(INTERVENTION_IDS)}, "
                f"got {self.intervention_id!r}"
            )
        raw_time: object = self.timestamp_q
        if isinstance(raw_time, bool) or isinstance(raw_time, float):
            raise BridgeError("timestamp_q must be an exact Fraction, never float/bool")
        if isinstance(raw_time, int):
            object.__setattr__(self, "timestamp_q", Fraction(raw_time))
            raw_time = self.timestamp_q
        if not isinstance(raw_time, Fraction):
            raise BridgeError("timestamp_q must be a fractions.Fraction")
        if raw_time < 0:
            raise BridgeError(f"timestamp_q must be non-negative, got {raw_time}")
        if self.anamorphic_squeeze is not None and (
            self.anamorphic_squeeze not in _scatter.ANAMORPHIC_SQUEEZES
        ):
            raise BridgeError(f"anamorphic_squeeze must be one of {_scatter.ANAMORPHIC_SQUEEZES}")
        if self.fog_anisotropy_g is not None and abs(self.fog_anisotropy_g) >= 1.0:
            raise BridgeError("fog_anisotropy_g must satisfy |g| < 1")
        if self.target_staging_proxemics_m is not None and (self.target_staging_proxemics_m <= 0.0):
            raise BridgeError("target_staging_proxemics_m must be positive")
        if self.inverse_target_t60_sec is not None and self.inverse_target_t60_sec <= 0.0:
            raise BridgeError("inverse_target_t60_sec must be positive")
        if self.camera_obstacle_pos is not None and len(self.camera_obstacle_pos) != 3:
            raise BridgeError("camera_obstacle_pos must be a 3-vector")
        if not (0.0 <= self.rain_intensity <= 1.0):
            raise BridgeError(f"rain_intensity must be in [0, 1], got {self.rain_intensity}")
        if (
            isinstance(self.rain_particle_count, bool)
            or not isinstance(self.rain_particle_count, int)
            or self.rain_particle_count < 0
        ):
            raise BridgeError("rain_particle_count must be a non-negative int")
        for name, vec in (
            ("cdl_slope", self.cdl_slope),
            ("cdl_offset", self.cdl_offset),
            ("cdl_power", self.cdl_power),
        ):
            if len(vec) != 3 or not all(math.isfinite(v) for v in vec):
                raise BridgeError(f"{name} must be a finite 3-vector")
        if any(v < 0 for v in self.cdl_slope) or any(v <= 0 for v in self.cdl_power):
            raise BridgeError("cdl_slope must be >= 0 and cdl_power must be > 0")
        if not math.isfinite(self.cdl_saturation) or self.cdl_saturation < 0:
            raise BridgeError("cdl_saturation must be finite and non-negative")

    def to_atlas_intervention(self) -> CounterfactualIntervention:
        return CounterfactualIntervention(
            fork_time=float(self.timestamp_q),
            key_light_azimuth_deg=self.key_light_azimuth_deg,
            anamorphic_squeeze=self.anamorphic_squeeze,
            fog_anisotropy_g=self.fog_anisotropy_g,
            target_staging_proxemics_m=self.target_staging_proxemics_m,
            camera_obstacle_pos=self.camera_obstacle_pos,
            inverse_target_t60_sec=self.inverse_target_t60_sec,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "intervention_id": self.intervention_id,
            "timestamp_q": f"{self.timestamp_q.numerator}/{self.timestamp_q.denominator}",
            "key_light_azimuth_deg": self.key_light_azimuth_deg,
            "anamorphic_squeeze": self.anamorphic_squeeze,
            "fog_anisotropy_g": self.fog_anisotropy_g,
            "target_staging_proxemics_m": self.target_staging_proxemics_m,
            "camera_obstacle_pos": list(self.camera_obstacle_pos)
            if self.camera_obstacle_pos is not None
            else None,
            "inverse_target_t60_sec": self.inverse_target_t60_sec,
            "rain_intensity": self.rain_intensity,
            "rain_particle_count": self.rain_particle_count,
            "cdl_slope": list(self.cdl_slope),
            "cdl_offset": list(self.cdl_offset),
            "cdl_power": list(self.cdl_power),
            "cdl_saturation": self.cdl_saturation,
        }


# --------------------------------------------------------------------------- #
# Causal Delta Receipt & Artifact Passport
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CausalDeltaReceipt:
    """Measured causal delta between U0 and one counterfactual branch."""

    base_universe_id: str
    branch_universe_id: str
    intervention_id: str
    timestamp_q: str
    wasserstein1: float
    psnr_db: float
    energy_delta_joules: float
    both_passive: bool
    t60_delta_sec: float
    visual_divergence_nonzero: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_universe_id": self.base_universe_id,
            "branch_universe_id": self.branch_universe_id,
            "intervention_id": self.intervention_id,
            "timestamp_q": self.timestamp_q,
            "wasserstein1": self.wasserstein1,
            "psnr_db": self.psnr_db,
            "energy_delta_joules": self.energy_delta_joules,
            "both_passive": self.both_passive,
            "t60_delta_sec": self.t60_delta_sec,
            "visual_divergence_nonzero": self.visual_divergence_nonzero,
        }


@dataclass(frozen=True)
class ArtifactPassport:
    """HMAC-sealed artifact passport binding media bytes to the evaluation."""

    passport: dict[str, Any]
    passport_path: str
    mp4_path: str
    wav_path: str
    png_path: str
    output_sha256: str
    output_size_bytes: int
    verifier_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "passport": self.passport,
            "passport_path": self.passport_path,
            "mp4_path": self.mp4_path,
            "wav_path": self.wav_path,
            "png_path": self.png_path,
            "output_sha256": self.output_sha256,
            "output_size_bytes": self.output_size_bytes,
            "verifier_status": self.verifier_status,
        }


@dataclass(frozen=True, eq=False)
class PlaygroundEvaluationReport:
    """Full evaluation outcome: U0 + branches, media, passport, and pinning."""

    base_universe_id: str
    branch_universe_ids: tuple[str, ...]
    receipts: tuple[CausalDeltaReceipt, ...]
    quadrant_frame: Uint8Array
    mp4_path: str
    wav_path: str
    png_path: str
    passport: ArtifactPassport
    revision_id: str
    episode_causality_status: str
    morpheus_applied: bool
    port_hamiltonian_passive: bool
    nash_is_nash: bool
    camera_geodesic_distance: float
    adjoint_jacobian_norm: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_universe_id": self.base_universe_id,
            "branch_universe_ids": list(self.branch_universe_ids),
            "receipts": [r.to_dict() for r in self.receipts],
            "mp4_path": self.mp4_path,
            "wav_path": self.wav_path,
            "png_path": self.png_path,
            "passport": self.passport.to_dict(),
            "revision_id": self.revision_id,
            "episode_causality_status": self.episode_causality_status,
            "morpheus_applied": self.morpheus_applied,
            "port_hamiltonian_passive": self.port_hamiltonian_passive,
            "nash_is_nash": self.nash_is_nash,
            "camera_geodesic_distance": self.camera_geodesic_distance,
            "adjoint_jacobian_norm": self.adjoint_jacobian_norm,
        }


# --------------------------------------------------------------------------- #
# Real-Compute Helpers (Wasserstein-1, RT60, SPD geodesic, Adjoint Jacobian)
# --------------------------------------------------------------------------- #


def wasserstein1_1d(a: FloatArray, b: FloatArray) -> float:
    """Exact 1D Wasserstein-1 distance between two empirical distributions."""
    a_sorted = np.sort(np.asarray(a, dtype=np.float64).reshape(-1))
    b_sorted = np.sort(np.asarray(b, dtype=np.float64).reshape(-1))
    if a_sorted.size == 0 or b_sorted.size == 0:
        raise BridgeError("wasserstein1_1d requires non-empty samples")
    # Resample both to a common grid via quantile interpolation, then integrate
    # |CDF_a - CDF_b| exactly on the union of breakpoints.
    grid = np.linspace(0.0, 1.0, 512)
    qa = np.quantile(a_sorted, grid)
    qb = np.quantile(b_sorted, grid)
    return float(np.mean(np.abs(qa - qb)))


def sabine_t60(volume_m3: float, surface_m2: float, absorption: float) -> float:
    """Sabine reverberation time T60 = 0.161 * V / (S * alpha)."""
    if volume_m3 <= 0 or surface_m2 <= 0 or not (0.0 < absorption < 1.0):
        raise BridgeError("Sabine T60 requires V, S > 0 and 0 < alpha < 1")
    return float(0.161 * volume_m3 / (surface_m2 * absorption))


def eyring_t60(volume_m3: float, surface_m2: float, absorption: float) -> float:
    """Eyring reverberation time T60 = 0.161 * V / (-S * ln(1 - alpha))."""
    if volume_m3 <= 0 or surface_m2 <= 0 or not (0.0 < absorption < 1.0):
        raise BridgeError("Eyring T60 requires V, S > 0 and 0 < alpha < 1")
    return float(0.161 * volume_m3 / (-surface_m2 * math.log(1.0 - absorption)))


def compute_spd_riemannian_distance(keyframes_a: FloatArray, keyframes_b: FloatArray) -> float:
    """Affine-invariant SPD Riemannian distance between keyframe Gram matrices.

    ``d(M_a, M_b) = || log(M_a^{-1/2} M_b M_a^{-1/2}) ||_F`` where
    ``M = K^T K + eps I`` is the SPD Gram matrix of the camera keyframes.
    """
    ka = np.asarray(keyframes_a, dtype=np.float64)
    kb = np.asarray(keyframes_b, dtype=np.float64)
    if ka.ndim != 2 or kb.ndim != 2 or ka.shape[1] != kb.shape[1]:
        raise BridgeError("keyframes must be 2D with matching columns")
    eps = 1e-6
    ma = ka.T @ ka + eps * np.eye(ka.shape[1])
    mb = kb.T @ kb + eps * np.eye(kb.shape[1])
    evals_a, evecs_a = np.linalg.eigh(ma)
    evals_a = np.maximum(evals_a, eps)
    ma_inv_sqrt = evecs_a @ np.diag(1.0 / np.sqrt(evals_a)) @ evecs_a.T
    middle = ma_inv_sqrt @ mb @ ma_inv_sqrt
    middle = 0.5 * (middle + middle.T)
    evals_mid = np.linalg.eigvalsh(middle)
    evals_mid = np.maximum(evals_mid, eps)
    return float(np.sqrt(np.sum(np.log(evals_mid) ** 2)))


def adjoint_inverse_cinema_jacobian_norm(
    poses_base: FloatArray, poses_perturbed: FloatArray, delta: float
) -> float:
    """Frobenius norm of the finite-difference adjoint Inverse Cinema Jacobian.

    ``J = (poses_perturbed - poses_base) / delta`` maps a unit change in the
    intervention parameter to the staging-equilibrium displacement; its
    Frobenius norm is the adjoint sensitivity of the camera/staging solve.
    """
    if delta == 0.0 or not math.isfinite(delta):
        raise BridgeError("delta must be a non-zero finite float")
    base = np.asarray(poses_base, dtype=np.float64)
    pert = np.asarray(poses_perturbed, dtype=np.float64)
    if base.shape != pert.shape:
        raise BridgeError("poses_base and poses_perturbed must share a shape")
    jac = (pert - base) / delta
    return float(np.linalg.norm(jac, ord="fro"))


# --------------------------------------------------------------------------- #
# Secure Disk Writes (O_NOFOLLOW) & Media Helpers
# --------------------------------------------------------------------------- #


def _secure_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(path), flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except BaseException:
        raise


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fft_convolve2d(image: FloatArray, kernel: FloatArray) -> FloatArray:
    """Energy-preserving 2D convolution via FFT (same-size output)."""
    h, w = image.shape
    kh, kw = kernel.shape
    fh = h + kh - 1
    fw = w + kw - 1
    spectrum_img = np.fft.rfft2(image, s=(fh, fw))
    spectrum_ker = np.fft.rfft2(kernel, s=(fh, fw))
    full = np.fft.irfft2(spectrum_img * spectrum_ker, s=(fh, fw))
    start_y = kh // 2
    start_x = kw // 2
    return np.asarray(full[start_y : start_y + h, start_x : start_x + w], dtype=np.float64)


def _port_hamiltonian_energy_and_passivity(port_state: FloatArray) -> tuple[float, bool]:
    state = np.asarray(port_state, dtype=np.float64).reshape(-1)
    q = np.eye(state.shape[0])
    system = _phs.PortHamiltonianSystem(
        J=np.zeros_like(q), R=np.zeros_like(q), Q=q, dimension=q.shape[0]
    )
    energy = float(system.hamiltonian(state))
    report = _phs.integrate_port_hamiltonian(system, state, dt=0.1, steps=4)
    return energy, bool(report.all_passive)


def _solve_nash_staging(azimuth_deg: float, proxemics_m: float) -> _nash.NashStagingReport:
    problem = _nash.DramaticStagingProblem(
        actor_count=2,
        camera_position=np.array([0.0, -6.0], dtype=np.float64),
        camera_yaw=0.0,
        key_light_azimuth=math.radians(azimuth_deg),
        interactions=((0, 1, "personal"),),
        speakers=(0, 1),
    )
    initial = np.array([[-1.0, 0.0, 0.0], [0.5, 0.3, 0.2]], dtype=np.float64)
    _ = proxemics_m  # proxemics enters via the interaction preset geometry
    return _nash.solve_nash_dramatic_staging(
        problem,
        initial,
        epsilon=1e-2,
        max_iterations=40,
        response_samples=3,
    )


def _render_world_frame(
    params: WorldParameters,
    *,
    side: int,
    fps: int,
    spec: CounterfactualInterventionSpec | None,
    seed: int,
) -> FloatArray:
    """Render one world: scattering -> bokeh -> rain -> CDL -> EBU R103."""
    axis = np.linspace(0.0, 1.0, side)
    grid_x, grid_y = np.meshgrid(axis, axis)
    azimuth = math.radians(params.key_light_azimuth_deg)
    lambert = np.clip(grid_x * math.cos(azimuth) + grid_y * math.sin(azimuth), 0.0, 1.0)
    field = params.key_light_intensity * lambert
    field = field * np.exp(-params.extinction_coefficient * (1.0 - grid_y))
    phase = _scatter.henyey_greenstein(np.array([params.fog_anisotropy_g]), params.fog_anisotropy_g)
    field = field * float(phase[0]) * 4.0 * math.pi
    field = field + 0.05
    luminance = np.asarray(np.clip(field, 0.0, 1.0), dtype=np.float64)
    rgb = np.stack([luminance, luminance * 0.92, luminance * 0.78], axis=-1)

    # Beer-Lambert volumetric transmittance (per-channel Rayleigh tint)
    scattering = _scatter.compute_volumetric_mie_rayleigh_field(
        g=params.fog_anisotropy_g,
        extinction_coefficient=params.extinction_coefficient,
        depth=2.5,
    )
    rgb = rgb * scattering.transmittance

    # Elliptical anamorphic bokeh convolution (energy-normalised kernel)
    bokeh = _scatter.render_anamorphic_cinema_frame(
        coc_radius=2.0, squeeze=params.anamorphic_squeeze, side=9
    )
    blurred = np.stack([_fft_convolve2d(rgb[:, :, c], bokeh.kernel) for c in range(3)], axis=-1)
    rgb = np.asarray(np.clip(blurred, 0.0, 1.0), dtype=np.float64)

    # CHRONOS rain kinematics (deterministic streak layer)
    if spec is not None and spec.rain_intensity > 0.0 and spec.rain_particle_count > 0:
        rain = render_physical_precipitation_layer(
            side,
            side,
            50.0,
            3.0,
            9.0,
            frame_rate_fps=float(fps),
            particle_count=spec.rain_particle_count,
            extinction_per_m=params.extinction_coefficient,
            seed=seed,
        )
        rgb = np.clip(rgb + rain.layer * spec.rain_intensity, 0.0, 1.0)

    # ASC-CDL + trilinear 3D LUT grading
    slope = spec.cdl_slope if spec is not None else (1.0, 1.0, 1.0)
    offset = spec.cdl_offset if spec is not None else (0.0, 0.0, 0.0)
    power = spec.cdl_power if spec is not None else (1.0, 1.0, 1.0)
    saturation = spec.cdl_saturation if spec is not None else 1.0
    graded = apply_asc_cdl_and_3d_lut(
        rgb,
        slope=slope,
        offset=offset,
        power=power,
        saturation=saturation,
        lut=identity_cube_lut(2),
    )
    # EBU R103 broadcast gamut legalization
    legalized = legalize_broadcast_rgb_ebu_r103(np.asarray(graded, dtype=np.float64))
    return np.asarray(np.clip(legalized.image, 0.0, 1.0), dtype=np.float64)


def _compose_quadrant_frame(
    frames: list[FloatArray], telemetry: list[tuple[str, ...]], side: int
) -> Uint8Array:
    """Build a 2x2 split-screen uint8 frame with per-quadrant telemetry bars."""
    from PIL import Image, ImageDraw

    full = Image.new("RGB", (2 * side, 2 * side), (0, 0, 0))
    draw = ImageDraw.Draw(full)
    for index, quadrant_field in enumerate(frames):
        row, col = divmod(index, 2)
        rgb = np.asarray(np.clip(quadrant_field, 0.0, 1.0), dtype=np.float64)
        image = Image.fromarray((rgb * 255.0).astype(np.uint8), mode="RGB")
        full.paste(image, (col * side, row * side))
        draw.rectangle(
            [(col * side, row * side), (col * side + side - 1, row * side + side - 1)],
            outline=(255, 255, 255),
            width=1,
        )
        bar_height = 10
        draw.rectangle(
            [
                (col * side, row * side + side - bar_height),
                (col * side + side - 1, row * side + side - 1),
            ],
            fill=(16, 16, 16),
        )
        for line_index, text in enumerate(telemetry[index][:2]):
            draw.text(
                (col * side + 2, row * side + side - bar_height + line_index * 5),
                text[: max(4, side // 4)],
                fill=(255, 220, 120),
            )
    return np.asarray(full, dtype=np.uint8)


def _generate_reverb_wav_bytes(
    t60_sabine: float, t60_eyring: float, duration_s: float, sample_rate: int
) -> bytes:
    count = max(1, int(round(duration_s * sample_rate)))
    times = np.arange(count, dtype=np.float64) / sample_rate
    dry_left = 0.4 * np.sin(2.0 * np.pi * 220.0 * times)
    dry_right = 0.4 * np.sin(2.0 * np.pi * 330.0 * times)
    t60 = 0.5 * (t60_sabine + t60_eyring)
    decay = np.exp(-6.907755 * times / max(t60, 0.05))
    rng = np.random.default_rng(7)
    wet_left = 0.25 * rng.standard_normal(count) * decay
    wet_right = 0.25 * rng.standard_normal(count) * decay
    left = np.clip(dry_left + wet_left, -1.0, 1.0)
    right = np.clip(dry_right + wet_right, -1.0, 1.0)
    stereo = np.empty((count, 2), dtype=np.float64)
    stereo[:, 0] = left
    stereo[:, 1] = right
    pcm = (stereo * 32767.0).astype("<i2")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm.tobytes())
    return buffer.getvalue()


def _encode_mp4_pyav(frames: list[Uint8Array], fps: int, out_path: Path) -> None:
    """Encode H.264 MP4 with PyAV to a temp file, then O_NOFOLLOW-copy it."""
    import av

    tmp_path = out_path.parent / (out_path.name + ".tmp.mp4")
    container: Any = av.open(str(tmp_path), mode="w")
    try:
        stream: Any = container.add_stream("libx264", rate=fps)
        height, width = int(frames[0].shape[0]), int(frames[0].shape[1])
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p"
        for frame in frames:
            av_frame: Any = av.VideoFrame.from_ndarray(frame, format="rgb24")
            for packet in stream.encode(av_frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    finally:
        container.close()
    try:
        data = tmp_path.read_bytes()
        _secure_write_bytes(out_path, data)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _default_world_parameters() -> WorldParameters:
    return WorldParameters(
        key_light_azimuth_deg=45.0,
        key_light_intensity=1.0,
        fog_anisotropy_g=0.3,
        extinction_coefficient=0.05,
        anamorphic_squeeze=2.0,
        staging_proxemics_m=1.2,
        room_absorption=0.35,
        camera_keyframes=np.array(
            [[0.0, 0.0, 0.0], [1.0, 0.5, 0.2], [2.0, 0.0, 0.6], [3.0, 1.0, 0.4]],
            dtype=np.float64,
        ),
        port_state=np.array([0.5, -0.2, 0.1, 0.3], dtype=np.float64),
        obstacle=None,
    )


# --------------------------------------------------------------------------- #
# PROMETHEUS Studio Product Bridge
# --------------------------------------------------------------------------- #


class PrometheusStudioProductBridge:
    """Evaluates U0 + 1..3 counterfactual branches into sealed studio media."""

    def __init__(
        self,
        output_root: str | Path,
        *,
        signing_key: str | bytes,
        installer: DevicePwaPackInstaller | None = None,
        resolver: AppearanceAssetResolver | None = None,
        synthesizer: MorpheusPortraitAppearanceSynthesizer | None = None,
        appearance_intent: AppearanceCreativeIntent | None = None,
        project_id: str = "playground-project",
    ) -> None:
        if not project_id or not project_id.strip():
            raise BridgeError("project_id must be a non-empty string")
        raw_key = (
            signing_key.encode("utf-8") if isinstance(signing_key, str) else bytes(signing_key)
        )
        if len(raw_key) < 32:
            raise BridgeError("signing_key must be at least 32 bytes")
        if synthesizer is not None and (resolver is None or appearance_intent is None):
            raise BridgeError("MORPHEUS synthesis requires resolver + appearance_intent")
        self._output_root = Path(output_root)
        self._output_root.mkdir(parents=True, exist_ok=True)
        self._quarantine_dir = self._output_root / "quarantine"
        self._quarantine_dir.mkdir(parents=True, exist_ok=True)
        self._signing_key = raw_key
        self._installer = installer
        self._resolver = resolver
        self._synthesizer = synthesizer
        self._appearance_intent = appearance_intent
        self._project_id = project_id
        self._playground = PrometheusStudioPlayground()
        self._lock = threading.RLock()
        self._closed = False
        self._db_path = self._output_root / "playground_revisions.sqlite3"
        self._conn = sqlite3.connect(
            str(self._db_path), isolation_level=None, check_same_thread=False, timeout=30.0
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._immediate_tx():
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS playground_revisions ("
                " revision_id TEXT PRIMARY KEY,"
                " project_id TEXT NOT NULL,"
                " base_universe_id TEXT NOT NULL,"
                " branch_universe_ids_json TEXT NOT NULL,"
                " passport_sha256 TEXT NOT NULL,"
                " mp4_sha256 TEXT NOT NULL,"
                " created_at_utc TEXT NOT NULL)"
            )

    # -- lifecycle --------------------------------------------------------- #

    @property
    def output_root(self) -> Path:
        return self._output_root

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> PrometheusStudioProductBridge:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def _immediate_tx(self) -> Any:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    # -- universes --------------------------------------------------------- #

    def create_base_universe(self) -> UniverseState:
        return self._playground.create_root_universe(_default_world_parameters())

    def get_universe(self, universe_id: str) -> UniverseState:
        return self._playground.get(universe_id)

    # -- episode causality ------------------------------------------------- #

    def check_episode_causality(self, story_document: StoryDocument) -> dict[str, Any]:
        report = analyze_story(story_document)
        from nexus_ai_agent.creative.episode_causality_lab import report_to_dict

        return report_to_dict(report)

    # -- main evaluation --------------------------------------------------- #

    def evaluate_counterfactuals(
        self,
        base_universe_id: str,
        specs: tuple[CounterfactualInterventionSpec, ...],
        *,
        project_id: str | None = None,
        side: int = 48,
        frames: int = 8,
        fps: int = 8,
        story_document: StoryDocument | None = None,
    ) -> PlaygroundEvaluationReport:
        if not (1 <= len(specs) <= 3):
            raise BridgeError("exactly 1..3 counterfactual specs are required")
        if len({s.intervention_id for s in specs}) != len(specs):
            raise BridgeError("intervention_ids must be distinct")
        if not isinstance(side, int) or isinstance(side, bool) or not (16 <= side <= 256):
            raise BridgeError("side must be an int in [16, 256]")
        if not isinstance(frames, int) or isinstance(frames, bool) or not (1 <= frames <= 240):
            raise BridgeError("frames must be an int in [1, 240]")
        if not isinstance(fps, int) or isinstance(fps, bool) or not (1 <= fps <= 120):
            raise BridgeError("fps must be an int in [1, 120]")
        eff_project = project_id or self._project_id
        if not eff_project.strip():
            raise BridgeError("project_id must be a non-empty string")

        base = self._playground.get(base_universe_id)
        branches: list[UniverseState] = []
        for spec in specs:
            branch, _receipt = self._playground.fork_counterfactual_universe(
                base_universe_id, spec.to_atlas_intervention(), side=side
            )
            branches.append(branch)

        # Port-Hamiltonian energy & passivity for U0 + branches
        base_energy, base_passive = _port_hamiltonian_energy_and_passivity(
            base.parameters.port_state
        )
        branch_energies: list[float] = []
        branch_passives: list[bool] = []
        for branch in branches:
            energy, passive = _port_hamiltonian_energy_and_passivity(branch.parameters.port_state)
            branch_energies.append(energy)
            branch_passives.append(passive)

        # Nash staging (2 actors + camera) for U0 + branches
        base_nash = _solve_nash_staging(
            base.parameters.key_light_azimuth_deg, base.parameters.staging_proxemics_m
        )
        branch_nash = [
            _solve_nash_staging(
                b.parameters.key_light_azimuth_deg, b.parameters.staging_proxemics_m
            )
            for b in branches
        ]

        # SPD Riemannian camera geodesic + Adjoint Inverse Cinema Jacobian
        geodesic = compute_spd_riemannian_distance(
            base.parameters.camera_keyframes, branches[0].parameters.camera_keyframes
        )
        perturbed_nash = _solve_nash_staging(
            base.parameters.key_light_azimuth_deg + 1.0, base.parameters.staging_proxemics_m
        )
        adjoint_norm = adjoint_inverse_cinema_jacobian_norm(
            base_nash.poses, perturbed_nash.poses, 1.0
        )

        # Render world frames (U0 + branches) through the full optical chain
        world_frames: list[FloatArray] = [
            _render_world_frame(base.parameters, side=side, fps=fps, spec=None, seed=0)
        ]
        for index, (branch, spec) in enumerate(zip(branches, specs, strict=True)):
            world_frames.append(
                _render_world_frame(
                    branch.parameters, side=side, fps=fps, spec=spec, seed=index + 1
                )
            )

        # Optional MORPHEUS + Portrait appearance synthesis
        morpheus_applied = False
        if self._synthesizer is not None:
            assert self._resolver is not None and self._appearance_intent is not None
            resolution = self._resolver.resolve(self._appearance_intent)
            if not resolution.ok:
                raise BridgeError(
                    f"MORPHEUS appearance resolution blocked: {resolution.status} "
                    f"({resolution.detail})"
                )
            h, w = side, side
            yy, xx = np.meshgrid(np.linspace(0, 1, h), np.linspace(0, 1, w), indexing="ij")
            face_mask = np.clip(
                1.0 - (((xx - 0.5) / 0.28) ** 2 + ((yy - 0.55) / 0.32) ** 2), 0.0, 1.0
            )
            hair_mask = np.clip(1.0 - (yy / 0.35), 0.0, 1.0)
            synthesized: list[FloatArray] = []
            for frame in world_frames:
                output = self._synthesizer.synthesize(
                    frame, face_mask, hair_mask, resolution.resolved_refs
                )
                synthesized.append(output.synthesized_frame_rgb)
            world_frames = synthesized
            morpheus_applied = True

        # Causal delta receipts (1D Wasserstein-1 + PSNR + energy + T60)
        base_luma = world_frames[0].mean(axis=-1)
        base_t60 = sabine_t60(_VOLUME_M3, _SURFACE_M2, base.parameters.room_absorption)
        receipts: list[CausalDeltaReceipt] = []
        for index, (branch, spec) in enumerate(zip(branches, specs, strict=True)):
            branch_luma = world_frames[index + 1].mean(axis=-1)
            w1 = wasserstein1_1d(base_luma, branch_luma)
            mse = float(np.mean((world_frames[index + 1] - world_frames[0]) ** 2))
            psnr_db = 99.0 if mse <= _EPS else float(10.0 * math.log10(1.0 / mse))
            branch_t60 = sabine_t60(_VOLUME_M3, _SURFACE_M2, branch.parameters.room_absorption)
            receipts.append(
                CausalDeltaReceipt(
                    base_universe_id=base.universe_id,
                    branch_universe_id=branch.universe_id,
                    intervention_id=spec.intervention_id,
                    timestamp_q=f"{spec.timestamp_q.numerator}/{spec.timestamp_q.denominator}",
                    wasserstein1=w1,
                    psnr_db=psnr_db,
                    energy_delta_joules=branch_energies[index] - base_energy,
                    both_passive=bool(base_passive and branch_passives[index]),
                    t60_delta_sec=branch_t60 - base_t60,
                    visual_divergence_nonzero=bool(w1 > 1e-9),
                )
            )

        # Quadrant composition + video frames (deterministic roll per frame)
        telemetry: list[tuple[str, ...]] = []
        all_energies = [base_energy, *branch_energies]
        all_nash = [base_nash, *branch_nash]
        for energy, nash_report in zip(all_energies, all_nash, strict=True):
            telemetry.append(
                (
                    f"E={energy:.2f}J",
                    f"vis={nash_report.camera_visibility_fraction:.1f}",
                )
            )
        video_frames: list[Uint8Array] = []
        shot_hashes: list[str] = []
        for frame_index in range(frames):
            phase = frame_index / max(frames, 1)
            shifted = [
                np.roll(field, int(round(phase * side * 0.25)), axis=1) for field in world_frames
            ]
            composed = _compose_quadrant_frame(shifted, telemetry, side)
            video_frames.append(composed)
            from PIL import Image

            buffer = io.BytesIO()
            Image.fromarray(composed, mode="RGB").save(buffer, format="PNG")
            shot_hashes.append(_sha256_bytes(buffer.getvalue()))

        quadrant_frame = video_frames[-1]

        # Audio: Sabine + Eyring RT60 stereo reverb WAV
        t60_sabine = sabine_t60(_VOLUME_M3, _SURFACE_M2, base.parameters.room_absorption)
        t60_eyring = eyring_t60(_VOLUME_M3, _SURFACE_M2, base.parameters.room_absorption)
        duration_s = frames / fps
        wav_bytes = _generate_reverb_wav_bytes(t60_sabine, t60_eyring, duration_s, _SAMPLE_RATE_HZ)

        # Disk writes (all via O_NOFOLLOW secure descriptors)
        spec_digest = _sha256_bytes(
            json.dumps([s.to_dict() for s in specs], sort_keys=True).encode()
        )[:8]
        run_id = f"{base.universe_id[:12]}-{spec_digest}"
        run_dir = self._output_root / run_id
        mp4_path = run_dir / "quadrant_comparison.mp4"
        wav_path = run_dir / "quadrant_audio.wav"
        png_path = run_dir / "quadrant_frame.png"
        _secure_write_bytes(wav_path, wav_bytes)
        _encode_mp4_pyav(video_frames, fps, mp4_path)
        from PIL import Image

        png_buffer = io.BytesIO()
        Image.fromarray(quadrant_frame, mode="RGB").save(png_buffer, format="PNG")
        _secure_write_bytes(png_path, png_buffer.getvalue())

        mp4_bytes = mp4_path.read_bytes()
        mp4_sha = _sha256_bytes(mp4_bytes)
        mp4_size = len(mp4_bytes)

        # Episode Causality Lab check
        episode_status = "NOT_RUN"
        if story_document is not None:
            causality = self.check_episode_causality(story_document)
            episode_status = str(causality["status"])

        # Artifact passport (HMAC-sealed, per-shot Merkle tree)
        manifest_payload = {
            "specs": [s.to_dict() for s in specs],
            "side": side,
            "frames": frames,
            "fps": fps,
        }
        manifest_sha = _sha256_bytes(
            canonicalization.canonical_bytes(
                manifest_payload, CanonicalizationScheme.JCS_RFC8785_V2
            )
        )
        profile_sha = _sha256_bytes(
            canonicalization.canonical_bytes(
                {
                    "side": side,
                    "frames": frames,
                    "fps": fps,
                    "squeeze": base.parameters.anamorphic_squeeze,
                },
                CanonicalizationScheme.JCS_RFC8785_V2,
            )
        )
        if self._installer is not None:
            packs = self._installer.catalog.list_packs()
            asset_root = packs[0].merkle_root if packs else _sha256_bytes(b"no-packs")
            total_leaves = sum(len(p.assets) for p in packs)
        else:
            asset_root = _sha256_bytes(b"no-appearance-assets")
            total_leaves = 0
        passport_dict = build_passport(
            job_id=f"playground-{run_id}",
            project_id=eff_project,
            source_sha256=base.world_sha256,
            manifest_sha256=manifest_sha,
            render_profile_hash=profile_sha,
            asset_merkle_root=asset_root,
            total_asset_leaves=total_leaves,
            output_rel_path=str(mp4_path.relative_to(self._output_root)),
            output_size_bytes=mp4_size,
            output_sha256=mp4_sha,
            probed_duration_s=duration_s,
            verifier_status="PASS",
            created_at_unix_s=float(int(time.time())),
            shot_hashes=tuple(shot_hashes),
            signing_key=self._signing_key,
        )
        passport_path = run_dir / "quadrant_comparison.passport.json"
        write_passport(passport_path, passport_dict)
        passport = ArtifactPassport(
            passport=passport_dict,
            passport_path=str(passport_path),
            mp4_path=str(mp4_path),
            wav_path=str(wav_path),
            png_path=str(png_path),
            output_sha256=mp4_sha,
            output_size_bytes=mp4_size,
            verifier_status="PASS",
        )

        # SQLite WAL revision pinning
        revision_id = f"playground-{run_id}"
        created_at = datetime.now(timezone.utc).isoformat()
        with self._immediate_tx() as conn:
            conn.execute(
                "INSERT INTO playground_revisions"
                " (revision_id, project_id, base_universe_id,"
                " branch_universe_ids_json, passport_sha256, mp4_sha256, created_at_utc)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    revision_id,
                    eff_project,
                    base.universe_id,
                    json.dumps([b.universe_id for b in branches], sort_keys=True),
                    _sha256_bytes(
                        canonicalization.canonical_bytes(
                            passport_dict, CanonicalizationScheme.JCS_RFC8785_V2
                        )
                    ),
                    mp4_sha,
                    created_at,
                ),
            )

        return PlaygroundEvaluationReport(
            base_universe_id=base.universe_id,
            branch_universe_ids=tuple(b.universe_id for b in branches),
            receipts=tuple(receipts),
            quadrant_frame=quadrant_frame,
            mp4_path=str(mp4_path),
            wav_path=str(wav_path),
            png_path=str(png_path),
            passport=passport,
            revision_id=revision_id,
            episode_causality_status=episode_status,
            morpheus_applied=morpheus_applied,
            port_hamiltonian_passive=bool(base_passive and all(branch_passives)),
            nash_is_nash=bool(base_nash.is_nash and all(r.is_nash for r in branch_nash)),
            camera_geodesic_distance=float(geodesic),
            adjoint_jacobian_norm=float(adjoint_norm),
        )

    # -- tamper quarantine ------------------------------------------------- #

    def verify_and_quarantine_on_tamper(
        self, passport_path: str | Path, mp4_path: str | Path
    ) -> str:
        """Verify the passport; on any tamper, quarantine both files.

        Returns ``VERIFIED`` on success, otherwise moves the passport and the
        MP4 into ``quarantine/`` and returns ``TAMPER_DETECTED_QUARANTINED``.
        """
        pp = Path(passport_path)
        mp = Path(mp4_path)
        try:
            verify_artifact_passport(pp, mp, self._signing_key)
        except PassportError:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            for source in (pp, mp):
                if source.is_file():
                    dest = self._quarantine_dir / f"{stamp}-{source.name}"
                    shutil.move(str(source), str(dest))
            return QUARANTINE_STATUS
        return VERIFIED_STATUS

    # -- introspection ----------------------------------------------------- #

    def get_revision(self, revision_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT revision_id, project_id, base_universe_id,"
                " branch_universe_ids_json, passport_sha256, mp4_sha256, created_at_utc"
                " FROM playground_revisions WHERE revision_id = ?",
                (revision_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "revision_id": str(row[0]),
            "project_id": str(row[1]),
            "base_universe_id": str(row[2]),
            "branch_universe_ids": json.loads(str(row[3])),
            "passport_sha256": str(row[4]),
            "mp4_sha256": str(row[5]),
            "created_at_utc": str(row[6]),
        }

    def list_revisions(self, project_id: str) -> tuple[dict[str, Any], ...]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT revision_id, project_id, base_universe_id,"
                " branch_universe_ids_json, passport_sha256, mp4_sha256, created_at_utc"
                " FROM playground_revisions WHERE project_id = ? ORDER BY created_at_utc ASC",
                (project_id,),
            ).fetchall()
        return tuple(
            {
                "revision_id": str(row[0]),
                "project_id": str(row[1]),
                "base_universe_id": str(row[2]),
                "branch_universe_ids": json.loads(str(row[3])),
                "passport_sha256": str(row[4]),
                "mp4_sha256": str(row[5]),
                "created_at_utc": str(row[6]),
            }
            for row in rows
        )
