"""OMEGA + ATLAS unified scientific dispatcher (Wave 7, item 4).

Every scientific kernel that lived in ``creative/atlas`` or
``creative/audio_engine`` without a production caller is imported, exposed and
*measured* here. The dispatcher is a typed, deterministic registry of
:class:`ScientificKernelSpec` entries; each entry names the module it closes,
the physical invariant the kernel claims, and a real-tensor micro-verification
that runs in milliseconds on deterministic synthetic inputs:

* energy / power conservation (ambisonic rotation orthonormality, HPSS
  reconstruction, WOLA perfect reconstruction, COLA windows, modal energies),
* PSD covariance preservation (Householder and SO(3) rotation matrices),
* contact momentum ``λ_n = m·v`` and LCP complementarity,
* ITU-R BS.1770 loudness (Bark mastering targets, −24 LKFS broadcast master),
* RFC 6962 / holographic Merkle + Reed-Solomon style reconstruction invariants,
* SHA-256 reproducibility of every digest the kernels mint.

Nothing here imports at module scope beyond NumPy: the kernels are imported
inside the verifier functions so the registry itself is cheap to import from a
FastAPI route function.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType, ModuleType
from typing import Any, Final, Literal

import numpy as np

__all__ = [
    "DEFAULT_SCIENTIFIC_REGISTRY",
    "KernelFamily",
    "KernelVerifier",
    "OmegaAtlasScientificDispatcher",
    "SCIENTIFIC_KERNEL_IDS",
    "ScientificDispatcherError",
    "ScientificKernelSpec",
    "ScientificPortfolioReport",
    "KernelVerification",
    "canonical_verification_bytes",
    "verify_all_scientific_kernels",
    "adjoint_reconstruction_verdict",
]

KernelFamily = Literal["atlas", "audio_engine", "composition"]

_ATLAS: Final[str] = "nexus_ai_agent.creative.atlas"
_AUDIO: Final[str] = "nexus_ai_agent.creative.audio_engine"
_COMPOSITION: Final[str] = "nexus_ai_agent.creative.composition"


class ScientificDispatcherError(RuntimeError):
    """Base class for dispatcher refusals."""


# --------------------------------------------------------------------------- #
# Results
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class KernelVerification:
    """One kernel's micro-verification: measured facts plus a pass/fail verdict."""

    kernel_id: str
    module_path: str
    family: KernelFamily
    invariant: str
    passed: bool
    metrics: Mapping[str, float]
    detail: str
    digest_sha256: str
    elapsed_ns: int = 0

    def canonical_bytes(self) -> bytes:
        """Deterministic bytes binding identity, verdict, metrics and detail (no timing)."""
        return canonical_verification_bytes(
            self.kernel_id,
            self.module_path,
            self.family,
            self.invariant,
            self.passed,
            self.metrics,
            self.detail,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kernel_id": self.kernel_id,
            "module_path": self.module_path,
            "family": self.family,
            "invariant": self.invariant,
            "passed": self.passed,
            "metrics": dict(sorted(self.metrics.items())),
            "detail": self.detail,
            "digest_sha256": self.digest_sha256,
            "elapsed_ns": self.elapsed_ns,
        }


def canonical_verification_bytes(
    kernel_id: str,
    module_path: str,
    family: KernelFamily,
    invariant: str,
    passed: bool,
    metrics: Mapping[str, float],
    detail: str,
) -> bytes:
    """Canonical (sorted, ``.17g`` float) bytes for a verification record."""
    lines = [f"kernel_id={kernel_id}", f"module_path={module_path}", f"family={family}"]
    lines.append(f"invariant={invariant}")
    lines.append(f"passed={str(passed).lower()}")
    lines.extend(f"metric.{k}={format(float(v), '.17g')}" for k, v in sorted(metrics.items()))
    lines.append(f"detail={detail}")
    return "\n".join(lines).encode("utf-8")


@dataclass(frozen=True)
class ScientificPortfolioReport:
    """The verification portfolio over the whole registry, in registry order."""

    results: tuple[KernelVerification, ...]
    elapsed_ns: int = 0

    @property
    def total_count(self) -> int:
        return len(self.results)

    @property
    def passed_count(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def all_passed(self) -> bool:
        return bool(self.results) and all(r.passed for r in self.results)

    @property
    def composite_sha256(self) -> str:
        """SHA-256 over every verification's canonical bytes: reproducible across runs."""
        h = hashlib.sha256()
        for r in self.results:
            h.update(len(r.canonical_bytes()).to_bytes(8, "big"))
            h.update(r.canonical_bytes())
        return h.hexdigest()

    @property
    def passed_kernel_ids(self) -> tuple[str, ...]:
        return tuple(r.kernel_id for r in self.results if r.passed)

    @property
    def failed_kernel_ids(self) -> tuple[str, ...]:
        return tuple(r.kernel_id for r in self.results if not r.passed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "creative.scientific-portfolio/1",
            "total_count": self.total_count,
            "passed_count": self.passed_count,
            "all_passed": self.all_passed,
            "composite_sha256": self.composite_sha256,
            "failed_kernel_ids": list(self.failed_kernel_ids),
            "results": [r.to_dict() for r in self.results],
            "elapsed_ns": self.elapsed_ns,
        }


@dataclass(frozen=True)
class _Measured:
    """What a verifier measured: metrics, a human detail line, and the verdict."""

    passed: bool
    metrics: Mapping[str, float]
    detail: str = ""


KernelVerifier = Callable[[], _Measured]


@dataclass(frozen=True)
class ScientificKernelSpec:
    """A registered scientific kernel: where it lives, what it claims, how to measure it."""

    kernel_id: str
    module_path: str
    family: KernelFamily
    invariant: str
    verifier: KernelVerifier


def _m(passed: bool, detail: str = "", **metrics: float) -> _Measured:
    return _Measured(passed=passed, metrics=MappingProxyType(dict(metrics)), detail=detail)


def _finite(metrics: Mapping[str, float]) -> bool:
    return all(math.isfinite(float(v)) for v in metrics.values())


# --------------------------------------------------------------------------- #
# ATLAS verifiers
# --------------------------------------------------------------------------- #


#: Adjoint-kernel verdict thresholds.  Each states a property of the experiment,
#: never the outcome that was observed:
#: * the Jacobian error must sit below the foreign module's own
#:   ``JACOBIAN_TOLERANCE`` (1e-6); the reference solve measures 7e-11 under
#:   numpy 1.26 and 0.0 under numpy 2.x;
#: * the reconstruction must beat its starting point: the prior is the ground
#:   truth perturbed by ``ADJOINT_PRIOR_PERTURBATION`` per coordinate (before
#:   clipping to the box), so a solve that learned nothing sits at rmse 0.1;
#:   the reference solve reaches 0.0559 -- identical to fifteen digits across
#:   BLAS builds *and* across both stop reasons of the solver;
#: * the data term must fall by at least three orders of magnitude; the
#:   reference solve falls 3085x (0.316 -> 1.02e-4) while a solver that stalls
#:   at the prior sits near 1x.
ADJOINT_PRIOR_PERTURBATION: Final[float] = 0.1
ADJOINT_RMSE_MAX: Final[float] = ADJOINT_PRIOR_PERTURBATION
ADJOINT_MIN_LOSS_REDUCTION: Final[float] = 1000.0


def adjoint_reconstruction_verdict(
    *,
    jacobian_error: float,
    jacobian_tolerance: float,
    parameter_rmse: float | None,
    initial_loss: float,
    final_loss: float,
) -> tuple[bool, dict[str, float]]:
    """Pure verdict on an inverse-cinema reconstruction: ``(passed, metrics)``.

    The solver's stop reason is deliberately not an input.  Its LM loop flags
    ``converged`` only when a step improves the loss by less than
    ``1e-14 * max(loss, 1)`` -- an absolute 1e-14 once the loss is ~1e-4 -- so
    whether the loop exits through that gate or through the damping cap
    (``damping > 1e12``) is float-path luck that differs between BLAS builds
    while the reconstruction is the same.  The verdict binds the reconstruction
    instead: the adjoint Jacobian agrees with central differences to within
    ``jacobian_tolerance``, the parameters are recovered to better than the
    perturbed prior (rmse < :data:`ADJOINT_RMSE_MAX`) and the data term fell by
    at least :data:`ADJOINT_MIN_LOSS_REDUCTION`.

    ``parameter_rmse`` is ``None`` when recovery was never measured (no ground
    truth was supplied).  A missing, NaN or infinite quantity is a rejection,
    never a pass; the metrics are returned as measured so the caller can see
    why.
    """
    loss_reduction = initial_loss / final_loss if final_loss > 0.0 else 0.0
    metrics: dict[str, float] = {
        "jacobian_error": jacobian_error,
        "parameter_rmse": float("nan") if parameter_rmse is None else parameter_rmse,
        "initial_loss": initial_loss,
        "final_loss": final_loss,
        "loss_reduction": loss_reduction,
    }
    passed = (
        math.isfinite(jacobian_tolerance)
        and jacobian_tolerance > 0.0
        and math.isfinite(jacobian_error)
        and jacobian_error < jacobian_tolerance
        and parameter_rmse is not None
        and math.isfinite(parameter_rmse)
        and parameter_rmse < ADJOINT_RMSE_MAX
        and math.isfinite(initial_loss)
        and math.isfinite(final_loss)
        and math.isfinite(loss_reduction)
        and loss_reduction >= ADJOINT_MIN_LOSS_REDUCTION
    )
    return passed, metrics


def _verify_adjoint_inverse_cinema_solver() -> _Measured:
    from nexus_ai_agent.creative.atlas import adjoint_inverse_cinema_solver as aic

    theta = np.array(aic.DEFAULT_PRIOR, dtype=np.float64)
    lower, upper = (np.asarray(b, dtype=np.float64) for b in aic.PARAMETER_BOUNDS)
    prior = np.clip(theta + ADJOINT_PRIOR_PERTURBATION, lower, upper)
    jacobian_error = float(aic.verify_adjoint_jacobian_accuracy(theta, step=1e-6))
    observation, _vis = aic.render_differentiable_scene_observation(theta)
    report = aic.solve_inverse_cinema_parameters(
        observation, prior=prior, ground_truth=theta, max_iterations=120
    )
    passed, measured = adjoint_reconstruction_verdict(
        jacobian_error=jacobian_error,
        jacobian_tolerance=float(aic.JACOBIAN_TOLERANCE),
        parameter_rmse=float(report.parameter_rmse),
        initial_loss=float(report.initial_loss),
        final_loss=float(report.final_loss),
    )
    return _m(
        passed,
        "adjoint Jacobian agrees with central differences; inverse solve recovers the prior",
        iterations=float(report.iterations),
        converged=float(bool(report.converged)),  # the stop reason: reported, never gating
        **measured,
    )


def _verify_atlas_ffmpeg() -> _Measured:
    from nexus_ai_agent.creative.atlas import atlas_ffmpeg as ff

    first = ff.ffmpeg_binary()
    second = ff.ffmpeg_binary()
    probe = ff.ffprobe_binary()
    ff.clear_cache()
    third = ff.ffmpeg_binary()
    stable = (first == second == third) and (first is None or len(first) > 0)
    return _m(
        stable,
        "binary resolution is cached, deterministic and survives a cache clear",
        resolved=float(first is not None),
        probe_resolved=float(probe is not None),
        stable=float(stable),
    )


def _verify_botanical_modal_wind() -> _Measured:
    from nexus_ai_agent.creative.atlas import botanical_modal_wind as bw

    stem = bw.ModalStem(
        length=2.0, youngs_modulus=1e9, area_moment=1e-8, density=700.0, cross_area=1e-4
    )
    omega_ratio = float(stem.omega(2) / stem.omega(1))
    beta_ratio = float((bw.CANTILEVER_BETA[1] / bw.CANTILEVER_BETA[0]) ** 2)
    gusts = bw.davenport_gusts(
        n_samples=2048, dt=0.05, mean_speed=8.0, turbulence_intensity=0.15, seed=3
    )
    freqs = np.fft.rfftfreq(gusts.samples.size, d=gusts.dt)
    psd = np.abs(np.fft.rfft(gusts.samples)) ** 2
    band = (freqs > 0.1) & (freqs < 2.0)
    slope = float(np.polyfit(np.log(freqs[band]), np.log(psd[band]), 1)[0])
    short = bw.davenport_gusts(
        n_samples=512, dt=0.05, mean_speed=8.0, turbulence_intensity=0.15, seed=3
    )
    response = bw.modal_wind_response(stem, short, modes=3)
    repeat = bw.modal_wind_response(stem, short, modes=3)
    energies = np.asarray(response.modal_energies, dtype=np.float64)
    tip = np.asarray(response.tip_displacement, dtype=np.float64)
    reproducible = bool(np.array_equal(tip, np.asarray(repeat.tip_displacement)))
    # A stem bends in the direction the wind pushes: the tip displacement
    # correlates with the gust it is driven by.
    correlation = float(np.corrcoef(tip, np.asarray(short.samples))[0, 1])
    passed = (
        abs(omega_ratio - beta_ratio) < 1e-9
        and abs(slope + 5.0 / 3.0) < 0.3
        and bool(response.converged)
        and bool(np.all(np.diff(energies) < 0.0))
        and reproducible
        and correlation > 0.5
        and bool(np.all(np.isfinite(tip)))
    )
    return _m(
        passed,
        "cantilever eigenfrequency ratio equals the beta-squared ratio; gust PSD ~ f^-5/3; "
        "modal energies decay with mode order",
        omega_ratio_error=abs(omega_ratio - beta_ratio),
        gust_psd_slope=slope,
        mode1_energy=float(energies[0]),
        mode3_energy=float(energies[2]),
        tip_displacement_max=float(np.max(np.abs(tip))),
        tip_gust_correlation=correlation,
        reproducible=float(reproducible),
    )


def _verify_holographic_equation_vault() -> _Measured:
    from nexus_ai_agent.creative.atlas import holographic_equation_vault as hv

    vault = hv.HolographicEquationVault(k=4, parity=2)
    statements = ("E = h f", "S = k log W", "dS >= 0", "F = ma", "i dt psi = H psi")
    for i, statement in enumerate(statements):
        vault.seal(f"eq-{i}", 7, statement)
    audit = vault.audit()
    payload = bytes(range(64))
    shards = hv.encode_shards(payload, k=4, n=6)
    any_k = hv.decode_shards({0: shards[0], 2: shards[2], 4: shards[4], 5: shards[5]}, k=4, n=6)
    root = hv.shard_merkle_root(shards)
    root_again = hv.shard_merkle_root(hv.encode_shards(payload, k=4, n=6))
    receipt = vault.receipt()
    flags = (
        bool(audit.mds_property_verified),
        bool(audit.any_k_reconstruction_verified),
        bool(audit.fewer_than_k_is_refused),
        bool(audit.tamper_is_detected),
    )
    passed = all(flags) and any_k == payload and root == root_again
    return _m(
        passed,
        "MDS property, any-k reconstruction, <k refusal and tamper detection all hold; "
        "shard Merkle root reproducible",
        equations=float(len(statements)),
        audit_flags=float(sum(flags)),
        redundancy=float(receipt.redundancy),
    )


def _verify_pack_coverage_seal() -> _Measured:
    from nexus_ai_agent.creative.atlas import pack_coverage_seal as pcs

    entries = pcs.build_entries(
        ["alpha", "beta", "gamma"],
        {"alpha": 100.0, "beta": 97.5, "gamma": 99.0},
        manifests=["alpha", "beta", "gamma"],
        canonical_targets=["alpha", "beta", "gamma"],
    )
    seal = pcs.seal_pack_coverage(entries, git_commit="0" * 40)
    again = pcs.seal_pack_coverage(entries, git_commit="0" * 40)
    weak = pcs.seal_pack_coverage(
        pcs.build_entries(
            ["alpha"],
            {"alpha": 80.0},
            manifests=["alpha"],
            canonical_targets=["alpha"],
        ),
        git_commit="0" * 40,
    )
    digest = hashlib.sha256(seal.canonical_bytes()).hexdigest()
    stable = digest == hashlib.sha256(again.canonical_bytes()).hexdigest()
    passed = bool(seal.verdict.accepted) and not weak.verdict.accepted and stable
    return _m(
        passed,
        "coverage >= threshold seals, coverage below threshold is refused, canonical bytes "
        "are SHA-256 reproducible",
        min_coverage=float(min(e.coverage_percent for e in entries)),
        accepted=float(seal.verdict.accepted),
        weak_refused=float(not weak.verdict.accepted),
        digest_stable=float(stable),
    )


def _verify_rigid_contact_pgs_lcp() -> _Measured:
    from nexus_ai_agent.creative.atlas import rigid_contact_pgs_lcp as pg

    floor = pg.RigidBody(mass=1.0, inertia=1.0, position=np.array([0.0, 1.0]), static=True)
    ball = pg.RigidBody(
        mass=1.0, inertia=0.1, position=np.array([0.0, 0.0]), velocity=np.array([3.0, 5.0])
    )
    contact = pg.Contact(
        a=0,
        b=1,
        point=np.array([0.0, 0.0]),
        normal=np.array([0.0, -1.0]),
        r_a=np.zeros(2),
        r_b=np.zeros(2),
        penetration=0.0,
        mu=0.5,
    )
    solution = pg.solve_contacts_pgs([floor, ball], [contact], sweeps=100, baumgarte=0.0)
    residual = float(pg.complementarity_residual([floor, ball], [contact], solution))
    impulse = float(solution.normal_impulses[0])
    impulse_error = abs(impulse - 5.0)
    cone_margin = float(solution.tangent_impulses[0]) - 0.5 * impulse
    final_vy = float(ball.velocity[1])
    passed = (
        impulse_error < 1e-6
        and residual < 1e-6
        and abs(final_vy) < 1e-6
        and cone_margin <= 1e-9
        and bool(solution.converged)
    )
    return _m(
        passed,
        "normal impulse equals m*v exactly (momentum), complementarity residual ~ 0, "
        "Coulomb cone respected",
        normal_impulse=impulse,
        impulse_error=impulse_error,
        complementarity_residual=residual,
        tangential_impulse=float(solution.tangent_impulses[0]),
        sweeps=float(solution.sweeps),
    )


def _verify_self_healing_linear_ledger() -> _Measured:
    from nexus_ai_agent.creative.atlas import self_healing_linear_ledger as shl

    ledger = shl.SelfHealingLinearLedger(k=4, parity=2)
    for i in range(3):
        ledger.append(f"record-{i}".encode())
    ledger.inject_shard_fault(0, 1)
    ledger.inject_shard_fault(2, 3)
    healing = ledger.heal()
    integrity = ledger.verify()
    digest = hashlib.sha256(ledger.canonical_bytes()).hexdigest()
    again = hashlib.sha256(ledger.canonical_bytes()).hexdigest()
    passed = (
        healing.intact_after
        and integrity.chain_intact
        and set(healing.healed_seqs) == {0, 2}
        and ledger.payload(0) == b"record-0"
        and digest == again
    )
    return _m(
        passed,
        "bit-rotted shards are healed from parity, the hash chain stays intact, canonical "
        "bytes are SHA-256 reproducible",
        entries=float(integrity.entry_count),
        healed=float(len(healing.healed_seqs)),
        tampered=float(len(healing.tampered_seqs)),
        unreadable=float(len(healing.unreadable_seqs)),
    )


def _verify_studio_render_adapter() -> _Measured:
    from nexus_ai_agent.creative.atlas import studio_render_adapter as sra
    from nexus_ai_agent.creative.studio.authorization import ProjectAccess
    from nexus_ai_agent.creative.studio.models import ActorIdentity

    actor = ActorIdentity(kind="service", actor_id="studio-renderer")
    grant = ProjectAccess(
        actor=actor, project_id="proj-1", permissions=frozenset({"project:write"})
    )
    decision = sra.studio_authorizer(grant, actor).authorize(
        operation=sra.STUDIO_RENDER_OPERATION, actor="atlas", project_id="proj-1", payload={}
    )
    read_only = ProjectAccess(
        actor=actor, project_id="proj-1", permissions=frozenset({"project:read"})
    )
    denied_code = "ALLOWED"
    try:
        sra.studio_authorizer(read_only, actor).authorize(
            operation="op", actor="atlas", project_id="proj-1", payload={}
        )
    except sra.StudioRenderError as exc:
        denied_code = exc.code
    mismatch_code = "ALLOWED"
    try:
        sra.studio_authorizer(grant, actor).authorize(
            operation="op", actor="mallory", project_id="proj-1", payload={}
        )
    except sra.StudioRenderError as exc:
        mismatch_code = exc.code
    permits_exact = bool(
        decision.permits("proj-1", "rev", sra.STUDIO_RENDER_OPERATION, "atlas", False)
    ) and not bool(decision.permits("proj-2", "rev", sra.STUDIO_RENDER_OPERATION, "atlas", False))
    passed = (
        decision.authorized
        and denied_code == "STUDIO_DENIED"
        and mismatch_code == "ACTOR_MISMATCH"
        and permits_exact
    )
    return _m(
        passed,
        "the studio grant decides ATLAS renders: write -> AUTHORIZED, read-only -> "
        "STUDIO_DENIED, foreign actor label -> ACTOR_MISMATCH",
        authorized=float(decision.authorized),
        denied=float(denied_code == "STUDIO_DENIED"),
        mismatch=float(mismatch_code == "ACTOR_MISMATCH"),
        permits_exact_target=float(permits_exact),
    )


def _verify_twin_taxonomy_provisioner() -> _Measured:
    from nexus_ai_agent.creative.atlas import twin_taxonomy_provisioner as tt

    provisioner = tt.TwinTaxonomyProvisioner(
        ["alpha", "beta", "gamma"], ["test_alpha", "test_beta", "test_gamma"]
    )
    taxonomy = provisioner.provision()
    report = provisioner.report()
    digest = hashlib.sha256(taxonomy.canonical_bytes()).hexdigest()
    again = hashlib.sha256(provisioner.provision().canonical_bytes()).hexdigest()
    passed = (
        len(taxonomy.pairs) == 3
        and report.provisioned
        and not report.untested_sources
        and not report.orphan_tests
        and digest == again
    )
    return _m(
        passed,
        "every source has a test twin and no orphan tests remain; canonical taxonomy bytes "
        "are SHA-256 reproducible",
        pairs=float(len(taxonomy.pairs)),
        untested=float(len(report.untested_sources)),
        orphans=float(len(report.orphan_tests)),
        digest_stable=float(digest == again),
    )


# --------------------------------------------------------------------------- #
# Audio-engine verifiers
# --------------------------------------------------------------------------- #


def _programme(sample_rate: int, seconds: float, rng: np.random.Generator) -> np.ndarray:
    n = int(sample_rate * seconds)
    t = np.arange(n, dtype=np.float64) / sample_rate
    tones = sum(
        np.sin(2 * np.pi * f * t + 0.3 * i) for i, f in enumerate((110.0, 220.0, 440.0, 1760.0))
    )
    programme = tones / 4.0 * (0.5 + 0.5 * np.sin(2 * np.pi * 0.7 * t)) * 0.3
    return programme + rng.standard_normal(n) * 1e-3


def _verify_ambisonics_binaural_fdn() -> _Measured:
    from nexus_ai_agent.creative.audio_engine import ambisonics_binaural_fdn as ab

    rng = np.random.default_rng(7)
    rotation = np.asarray(ab.ambisonic_rotation_matrix(1, yaw=1.1, pitch=0.4, roll=-0.3))
    orthogonality_error = float(np.abs(rotation @ rotation.T - np.eye(rotation.shape[0])).max())
    sources = rng.standard_normal((4, 4096)) * 0.1
    encoded = np.asarray(
        ab.encode_ambisonics(sources, azimuth=np.array([-0.5, 0.3, 1.2, 2.0]), order=1)
    )
    rotated = np.asarray(ab.rotate_ambisonics(encoded, yaw=1.1, pitch=0.4, roll=-0.3))
    energy_ratio = float((rotated**2).sum() / (encoded**2).sum())
    householder = np.asarray(ab.householder_matrix(8))
    householder_error = float(np.abs(householder @ householder.T - np.eye(8)).max())
    itd_side = float(ab.woodworth_itd(math.pi / 2))
    itd_front = float(ab.woodworth_itd(0.0))
    passed = (
        orthogonality_error < 1e-9
        and householder_error < 1e-9
        and abs(energy_ratio - 1.0) < 1e-9
        and 0.0005 < itd_side < 0.0007
        and itd_front == 0.0
    )
    return _m(
        passed,
        "SO(3) ambisonic rotation and Householder mixing are orthonormal (covariance/energy "
        "preserved); Woodworth ITD is 0 at front and ~0.65 ms at the side",
        rotation_orthogonality_error=orthogonality_error,
        householder_orthogonality_error=householder_error,
        energy_ratio=energy_ratio,
        itd_side_s=itd_side,
        itd_front_s=itd_front,
    )


def _verify_av_subframe_foley_sync() -> _Measured:
    from nexus_ai_agent.creative.audio_engine import av_subframe_foley_sync as av

    rng = np.random.default_rng(11)
    reference = rng.standard_normal(24000)
    delayed = np.asarray(av.fractional_time_shift(reference, 37.25))
    estimate = av.gcc_phat(reference, delayed, sample_rate=24000.0, max_lag_seconds=0.1)
    offset_error = abs(float(estimate.offset_samples) - 37.25)
    collision = av.FoleyCollision(sample_index=100, material="wood", seed=1)
    foley = np.asarray(
        av.render_collision_foley((collision,), length_samples=2400, sample_rate=24000)
    )
    digest = hashlib.sha256(foley.tobytes()).hexdigest()
    again = hashlib.sha256(
        np.asarray(
            av.render_collision_foley((collision,), length_samples=2400, sample_rate=24000)
        ).tobytes()
    ).hexdigest()
    passed = offset_error < 0.1 and digest == again and float(np.max(np.abs(foley))) > 0.0
    return _m(
        passed,
        "GCC-PHAT recovers a 37.25-sample fractional delay within 0.1 samples; rendered foley "
        "is byte-reproducible",
        offset_samples=float(estimate.offset_samples),
        offset_error_samples=offset_error,
        peak_margin=float(estimate.peak_margin),
        within_itu_window=float(av.within_itu_window(float(estimate.offset_seconds) * 1000.0)),
        foley_digest_stable=float(digest == again),
    )


def _verify_cinema_kernels() -> _Measured:
    from nexus_ai_agent.creative.audio_engine import cinema_kernels as ck
    from nexus_ai_agent.creative.audio_engine import loudness_bs1770 as lb

    sample_rate = 24000
    rng = np.random.default_rng(7)
    programme = _programme(sample_rate, 2.0, rng)
    stereo = np.stack([programme, programme * 0.9], axis=1)
    result = ck.master_bark_psychoacoustic(stereo, sample_rate=sample_rate, target_lufs=-23.0)
    measured = lb.measure_bs1770_numpy(ck._to_mono(result.mastered), sample_rate=sample_rate)  # noqa: SLF001
    bark_1k = float(ck.zwicker_bark_hz(1000.0))
    achieved = float(result.achieved_lufs)
    lufs = float(measured.lufs) if measured.lufs is not None else float("nan")
    peak_ceiling = float(result.peak_ceiling_dbtp)
    passed = (
        abs(achieved - float(result.target_lufs)) <= 0.1
        and float(result.achieved_true_peak_dbtp) <= peak_ceiling + 0.05
        and math.isfinite(lufs)
        and abs(lufs - achieved) < 2.5
        and 8.0 <= bark_1k <= 9.5
    )
    return _m(
        passed,
        "Bark psychoacoustic master hits the target loudness within tolerance under a true-peak "
        "ceiling; BS.1770 meter agrees within 2.5 LU; Zwicker bark of 1 kHz ~ 8.5",
        achieved_lufs=achieved,
        bs1770_lufs=lufs,
        true_peak_dbtp=float(result.achieved_true_peak_dbtp),
        peak_ceiling_dbtp=peak_ceiling,
        bands_boosted=float(len(result.bands_boosted)),
        bark_1k_hz=bark_1k,
    )


def _verify_forensic_qc() -> _Measured:
    from nexus_ai_agent.creative.audio_engine import forensic_qc as fq

    rng = np.random.default_rng(5)
    left = rng.standard_normal(24000) * 0.3
    inverted = fq.analyze_forensic_audio_qc(np.stack([left, -left]), sample_rate=24000)
    coherent = fq.analyze_forensic_audio_qc(np.stack([left, left]), sample_rate=24000)
    clipped = left.copy()
    clipped[:240] = 1.0
    clipping = fq.analyze_forensic_audio_qc(np.stack([clipped, clipped]), sample_rate=24000)
    clipped_count = int(clipping.clipped_sample_count)
    correlation = (
        float(inverted.stereo_phase_correlation)
        if inverted.stereo_phase_correlation is not None
        else float("nan")
    )
    # L = -R cancels perfectly in the mono foldback: the loss is -inf, floored
    # at -120 dB so the metric stays a finite, orderable number.
    foldback_loss = max(float(inverted.mono_foldback_loss_db), -120.0)
    passed = (
        inverted.mono_foldback_risk
        and not coherent.mono_foldback_risk
        and abs(correlation + 1.0) < 1e-6
        and foldback_loss <= -6.0
        and clipped_count >= 480
        and clipping.max_consecutive_clipped_samples == 240
        and "clipped_samples" in clipping.codes
    )
    return _m(
        passed,
        "phase-inverted stereo is flagged as a mono-foldback risk (correlation -1), coherent "
        "stereo is not, hard-clipped runs are counted",
        inverted_correlation=correlation,
        inverted_foldback_loss_db=foldback_loss,
        inverted_risk=float(inverted.mono_foldback_risk),
        coherent_risk=float(coherent.mono_foldback_risk),
        clipped_samples=float(clipped_count),
        longest_clip_run=float(clipping.max_consecutive_clipped_samples),
    )


def _verify_master_cinema_pipeline() -> _Measured:
    from nexus_ai_agent.creative.audio_engine import master_cinema_pipeline as mc

    sample_rate = 24000
    rng = np.random.default_rng(7)
    n = sample_rate
    dialogue = _programme(sample_rate, 1.0, rng)
    music = rng.standard_normal(n) * 0.2
    foley = rng.standard_normal(n) * 0.2
    motion = np.abs(rng.standard_normal(24))
    first = mc.run_master_cinema_audio_pipeline(
        dialogue, music, foley, motion, sample_rate=sample_rate, frame_rate=24.0
    )
    second = mc.run_master_cinema_audio_pipeline(
        dialogue, music, foley, motion, sample_rate=sample_rate, frame_rate=24.0
    )
    root = bytes(first.root).hex()
    root_again = bytes(second.root).hex()
    peak = float(first.true_peak_dbtp) if first.true_peak_dbtp is not None else float("nan")
    passed = (
        first.status == "PASS"
        and first.samples.shape == (2, n)
        and first.lufs is not None
        and first.true_peak_dbtp is not None
        and math.isfinite(peak)
        and root == root_again
        and len(first.proofs) > 0
    )
    return _m(
        passed,
        "the cinema master pipeline renders a stereo master at PASS with a Merkle lineage root "
        "that is reproducible across runs",
        status_pass=float(first.status == "PASS"),
        integrated_lufs=float(first.lufs) if first.lufs is not None else float("nan"),
        true_peak_dbtp=peak,
        stage_hashes=float(len(first.stage_hashes)),
        proofs=float(len(first.proofs)),
        root_stable=float(root == root_again),
    )


def _verify_psychoacoustic_bark_mastering() -> _Measured:
    from nexus_ai_agent.creative.audio_engine import loudness_bs1770 as lb
    from nexus_ai_agent.creative.audio_engine import psychoacoustic_bark_mastering as pb

    sample_rate = 24000
    rng = np.random.default_rng(7)
    dialogue = _programme(sample_rate, 1.0, rng)
    music = rng.standard_normal(dialogue.size) * 0.2
    sfx = rng.standard_normal(dialogue.size) * 0.2
    result = pb.master_dialogue_music_sfx(dialogue, music, sfx, sample_rate=sample_rate)
    lufs = float(result.measurement.lufs) if result.measurement.lufs is not None else float("nan")
    target = np.arange(0.0, 25.0, 1.0)
    masker = np.full_like(target, 5.0)
    spread = np.asarray(pb.spreading_db(target, masker, np.full_like(target, 70.0)))
    difference = target - masker
    expected_up = -min(max(27.0 - 0.37 * 30.0, 10.0), 27.0)  # level 70 dB SPL
    expected = np.where(difference < 0, 25.0 * difference, expected_up * difference)
    spread_error = float(np.abs(spread - expected).max())
    quiet_masker = np.asarray(pb.spreading_db(target, masker, np.full_like(target, 40.0)))
    spread_error_quiet = float(
        np.abs(quiet_masker - np.where(difference < 0, 25.0 * difference, -27.0 * difference)).max()
    )
    # BS.1770 meter semantics on the same meter the master uses: identical channels
    # sum by +3.01 LU and a -6 dB gain lowers loudness by exactly 6 LU.
    sine = np.sin(2 * np.pi * 997.0 * np.arange(sample_rate) / sample_rate) * 0.1
    mono = lb.measure_bs1770_numpy(sine, sample_rate=sample_rate)
    stereo = lb.measure_bs1770_numpy(np.stack([sine, sine]), sample_rate=sample_rate)
    quiet = lb.measure_bs1770_numpy(sine * 0.5, sample_rate=sample_rate)
    assert mono.lufs is not None and stereo.lufs is not None and quiet.lufs is not None
    summation_error = abs((stereo.lufs - mono.lufs) - 3.0103)
    linearity_error = abs((mono.lufs - quiet.lufs) - 6.0206)
    true_peak = (
        float(result.measurement.true_peak_dbtp)
        if result.measurement.true_peak_dbtp is not None
        else float("nan")
    )
    passed = (
        math.isfinite(lufs)
        and abs(lufs - float(pb.BROADCAST_LKFS)) <= 0.5
        and true_peak <= float(pb.TRUE_PEAK_LIMIT_DBTP) + 0.1
        and spread_error < 1e-9
        and spread_error_quiet < 1e-9
        and summation_error < 0.01
        and linearity_error < 0.01
    )
    return _m(
        passed,
        "dialogue/music/SFX master lands on the -24 LKFS broadcast target under a true-peak "
        "ceiling; the spreading function follows 25 dB/bark below and the level-dependent "
        "27 - 0.37 (L - 40) dB/bark above the masker; BS.1770 channel summation (+3.01 LU) and "
        "gain linearity (-6 dB -> -6 LU) are exact",
        integrated_lufs=lufs,
        true_peak_dbtp=true_peak,
        gain_db=float(result.gain_db),
        speech_margin_reached=float(result.masking.margin_reached),
        spreading_error_db=spread_error,
        spreading_error_quiet_db=spread_error_quiet,
        bs1770_summation_error_db=summation_error,
        bs1770_linearity_error_db=linearity_error,
    )


def _verify_spectral_voice_restoration() -> _Measured:
    from nexus_ai_agent.creative.audio_engine import spectral_voice_restoration as sv

    rng = np.random.default_rng(3)
    sample_rate = 24000
    t = np.arange(8000) / sample_rate
    clean = (np.sin(2 * np.pi * 180.0 * t) + 0.5 * np.sin(2 * np.pi * 1240.0 * t)) * 0.25
    frames = sv.wola_analyse(clean, frame_length=1024, overlap=0.75)
    rebuilt = np.asarray(sv.wola_synthesise(frames.spectrum, frames))
    reconstruction_error = float(np.sqrt(np.mean((rebuilt[: clean.size] - clean) ** 2)))
    noisy = clean + rng.standard_normal(clean.size) * 0.1
    denoised = np.asarray(sv.mmse_lsa_denoise(noisy, sample_rate=sample_rate).samples)
    metrics = sv.restoration_metrics(clean, noisy, denoised, sample_rate=sample_rate)
    passed = reconstruction_error < 1e-9 and metrics.snr_gain_db > 3.0
    return _m(
        passed,
        "WOLA analysis/synthesis is a perfect reconstruction (energy conserved) and MMSE-LSA "
        "denoising improves SNR by more than 3 dB",
        wola_reconstruction_error=reconstruction_error,
        snr_before_db=float(metrics.snr_before_db),
        snr_after_db=float(metrics.snr_after_db),
        snr_gain_db=float(metrics.snr_gain_db),
    )


def _verify_spine_lineage() -> _Measured:
    from nexus_ai_agent.creative.audio_engine import spine_lineage as sl

    raw = [f"leaf-{i}".encode() for i in range(9)]
    leaves = [sl.merkle_leaf_hash(leaf, total_leaves=9) for leaf in raw]
    root = sl.merkle_root(leaves, strict=True)
    verified = [
        sl.verify_merkle_inclusion(
            leaf=leaf,
            index=i,
            total_leaves=9,
            proof=sl.merkle_inclusion_proof(leaves, i),
            root=root,
            bind_tree_size=True,
        )
        for i, leaf in enumerate(raw)
    ]
    forged = sl.verify_merkle_inclusion(
        leaf=b"leaf-3-forged",
        index=3,
        total_leaves=9,
        proof=sl.merkle_inclusion_proof(leaves, 3),
        root=root,
        bind_tree_size=True,
    )
    resized = sl.verify_merkle_inclusion(
        leaf=raw[3],
        index=3,
        total_leaves=6,
        proof=sl.merkle_inclusion_proof(leaves, 3),
        root=root,
        bind_tree_size=True,
    )
    root_again = sl.merkle_root(
        [sl.merkle_leaf_hash(leaf, total_leaves=9) for leaf in raw], strict=True
    )
    passed = all(verified) and not forged and not resized and root == root_again
    return _m(
        passed,
        "RFC 6962 inclusion proofs verify for every leaf; a forged leaf and a wrong claimed "
        "tree size are both refused; the root is reproducible",
        leaves=float(len(raw)),
        verified=float(sum(1 for v in verified if v)),
        forged_refused=float(not forged),
        size_malleability_refused=float(not resized),
    )


def _verify_stereo_hpss() -> _Measured:
    from nexus_ai_agent.creative.audio_engine import stereo_hpss as hp

    rng = np.random.default_rng(9)
    sample_rate = 24000
    mixture = rng.standard_normal(6000) * 0.3
    separated = hp.hpss_separate(mixture, sample_rate=sample_rate, frame_length=1024)
    left = rng.standard_normal(6000) * 0.3
    right = rng.standard_normal(6000) * 0.3
    mid, side = hp.to_mid_side(left, right)
    left_back, right_back = hp.from_mid_side(mid, side)
    round_trip = float(max(np.abs(left - left_back).max(), np.abs(right - right_back).max()))
    passed = (
        separated.reconstruction_error < 1e-9
        and separated.mask_sum_error < 1e-9
        and round_trip < 1e-12
    )
    return _m(
        passed,
        "harmonic + percussive reconstruct the mixture exactly (energy conserved, masks sum to "
        "one); mid/side transform round-trips exactly",
        reconstruction_error=float(separated.reconstruction_error),
        mask_sum_error=float(separated.mask_sum_error),
        mid_side_round_trip_error=round_trip,
        harmonic_energy=float((np.asarray(separated.harmonic) ** 2).sum()),
        percussive_energy=float((np.asarray(separated.percussive) ** 2).sum()),
    )


def _verify_wiener_denoise() -> _Measured:
    from nexus_ai_agent.creative.audio_engine import wiener_denoise as wd

    rng = np.random.default_rng(13)
    sample_rate = 24000
    window = np.asarray(wd.cola_window(1024, 0.75))
    hop = 256
    overlap_add = np.zeros(4096 + 2048)
    for start in range(0, 4096, hop):
        overlap_add[start : start + 1024] += window
    cola_deviation = float(np.ptp(overlap_add[1024 : 1024 + hop * 2]))
    t = np.arange(8000) / sample_rate
    clean = (np.sin(2 * np.pi * 220.0 * t) + 0.5 * np.sin(2 * np.pi * 1310.0 * t)) * 0.25
    noisy = clean + rng.standard_normal(clean.size) * 0.1
    result = wd.wiener_denoise(noisy, sample_rate=sample_rate, clean_reference=clean)
    passed = cola_deviation < 1e-9 and float(result.snr_gain_db or -99.0) > 3.0
    return _m(
        passed,
        "the COLA window overlap-adds to unity (energy conserved) and Wiener suppression "
        "improves SNR by more than 3 dB on a tonal signal",
        cola_deviation=cola_deviation,
        snr_gain_db=float(result.snr_gain_db) if result.snr_gain_db is not None else float("nan"),
        reconstruction_error=float(result.reconstruction_error),
        mean_gain=float(np.mean(result.mean_gain)),
    )


# --------------------------------------------------------------------------- #
# Composition registry verifiers (catalog closures)
# --------------------------------------------------------------------------- #


def _verify_portrait_ops_registry() -> _Measured:
    from nexus_ai_agent.creative.composition import portrait_ops as po

    # ``DOMAIN`` is defined here; ``portrait_ops`` only re-exports the name.
    from nexus_ai_agent.creative.packs.portrait.models import DOMAIN as PORTRAIT_DOMAIN

    registry = po.build_portrait_registry()
    operations = tuple(sorted(registry.list_operations(PORTRAIT_DOMAIN)))
    digest = hashlib.sha256("|".join(operations).encode()).hexdigest()
    again = hashlib.sha256(
        "|".join(sorted(po.build_portrait_registry().list_operations(PORTRAIT_DOMAIN))).encode()
    ).hexdigest()
    deterministic = all(registry.get_spec(op).deterministic for op in operations)
    passed = len(operations) == 11 and digest == again and deterministic
    return _m(
        passed,
        "the portrait.refine capability registry lists the eleven deterministic NumPy "
        "operations reproducibly",
        operations=float(len(operations)),
        deterministic=float(deterministic),
        digest_stable=float(digest == again),
    )


def _verify_scene_ops_registry() -> _Measured:
    from nexus_ai_agent.creative.composition import scene_ops as so

    # ``DOMAIN`` is defined here; ``scene_ops`` only re-exports the name.
    from nexus_ai_agent.creative.packs.scene.models import DOMAIN as SCENE_DOMAIN

    registry = so.build_scene_registry()
    operations = tuple(sorted(registry.list_operations(SCENE_DOMAIN)))
    digest = hashlib.sha256("|".join(operations).encode()).hexdigest()
    again = hashlib.sha256(
        "|".join(sorted(so.build_scene_registry().list_operations(SCENE_DOMAIN))).encode()
    ).hexdigest()
    deterministic = all(registry.get_spec(op).deterministic for op in operations)
    passed = len(operations) == 14 and digest == again and deterministic
    return _m(
        passed,
        "the scene.imaging capability registry lists the fourteen deterministic NumPy "
        "operations reproducibly",
        operations=float(len(operations)),
        deterministic=float(deterministic),
        digest_stable=float(digest == again),
    )


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #

_SPECS: Final[tuple[ScientificKernelSpec, ...]] = (
    ScientificKernelSpec(
        kernel_id="atlas.adjoint_inverse_cinema_solver",
        module_path=f"{_ATLAS}.adjoint_inverse_cinema_solver",
        family="atlas",
        invariant="adjoint Jacobian == finite-difference Jacobian; inverse solve recovers truth",
        verifier=_verify_adjoint_inverse_cinema_solver,
    ),
    ScientificKernelSpec(
        kernel_id="atlas.atlas_ffmpeg",
        module_path=f"{_ATLAS}.atlas_ffmpeg",
        family="atlas",
        invariant="ffmpeg/ffprobe binary resolution is deterministic and cache-safe",
        verifier=_verify_atlas_ffmpeg,
    ),
    ScientificKernelSpec(
        kernel_id="atlas.botanical_modal_wind",
        module_path=f"{_ATLAS}.botanical_modal_wind",
        family="atlas",
        invariant="cantilever eigenfrequency ratio = beta^2 ratio; Davenport PSD ~ f^-5/3",
        verifier=_verify_botanical_modal_wind,
    ),
    ScientificKernelSpec(
        kernel_id="atlas.holographic_equation_vault",
        module_path=f"{_ATLAS}.holographic_equation_vault",
        family="atlas",
        invariant="MDS any-k reconstruction, <k refusal, tamper detection, Merkle root stable",
        verifier=_verify_holographic_equation_vault,
    ),
    ScientificKernelSpec(
        kernel_id="atlas.pack_coverage_seal",
        module_path=f"{_ATLAS}.pack_coverage_seal",
        family="atlas",
        invariant="coverage threshold verdict + SHA-256 reproducible canonical seal bytes",
        verifier=_verify_pack_coverage_seal,
    ),
    ScientificKernelSpec(
        kernel_id="atlas.rigid_contact_pgs_lcp",
        module_path=f"{_ATLAS}.rigid_contact_pgs_lcp",
        family="atlas",
        invariant="normal impulse = m*v (momentum), complementarity ~ 0, Coulomb cone",
        verifier=_verify_rigid_contact_pgs_lcp,
    ),
    ScientificKernelSpec(
        kernel_id="atlas.self_healing_linear_ledger",
        module_path=f"{_ATLAS}.self_healing_linear_ledger",
        family="atlas",
        invariant="bit-rot healed from parity, hash chain intact, canonical bytes stable",
        verifier=_verify_self_healing_linear_ledger,
    ),
    ScientificKernelSpec(
        kernel_id="atlas.studio_render_adapter",
        module_path=f"{_ATLAS}.studio_render_adapter",
        family="atlas",
        invariant="studio grant decides ATLAS renders (write ok, read-only denied, actor bound)",
        verifier=_verify_studio_render_adapter,
    ),
    ScientificKernelSpec(
        kernel_id="atlas.twin_taxonomy_provisioner",
        module_path=f"{_ATLAS}.twin_taxonomy_provisioner",
        family="atlas",
        invariant="every source has a test twin; taxonomy bytes SHA-256 reproducible",
        verifier=_verify_twin_taxonomy_provisioner,
    ),
    ScientificKernelSpec(
        kernel_id="audio_engine.ambisonics_binaural_fdn",
        module_path=f"{_AUDIO}.ambisonics_binaural_fdn",
        family="audio_engine",
        invariant="orthonormal ambisonic rotation/Householder (energy + covariance preserved)",
        verifier=_verify_ambisonics_binaural_fdn,
    ),
    ScientificKernelSpec(
        kernel_id="audio_engine.av_subframe_foley_sync",
        module_path=f"{_AUDIO}.av_subframe_foley_sync",
        family="audio_engine",
        invariant="GCC-PHAT sub-sample A/V offset recovery; foley render byte-reproducible",
        verifier=_verify_av_subframe_foley_sync,
    ),
    ScientificKernelSpec(
        kernel_id="audio_engine.cinema_kernels",
        module_path=f"{_AUDIO}.cinema_kernels",
        family="audio_engine",
        invariant="Bark master hits target LUFS under the true-peak ceiling (BS.1770 agree)",
        verifier=_verify_cinema_kernels,
    ),
    ScientificKernelSpec(
        kernel_id="audio_engine.forensic_qc",
        module_path=f"{_AUDIO}.forensic_qc",
        family="audio_engine",
        invariant="phase-inverted stereo flagged (corr -1), clip runs counted",
        verifier=_verify_forensic_qc,
    ),
    ScientificKernelSpec(
        kernel_id="audio_engine.master_cinema_pipeline",
        module_path=f"{_AUDIO}.master_cinema_pipeline",
        family="audio_engine",
        invariant="cinema master renders PASS with a reproducible Merkle lineage root",
        verifier=_verify_master_cinema_pipeline,
    ),
    ScientificKernelSpec(
        kernel_id="audio_engine.psychoacoustic_bark_mastering",
        module_path=f"{_AUDIO}.psychoacoustic_bark_mastering",
        family="audio_engine",
        invariant="-24 LKFS broadcast master; ISO spreading 15/25 dB per bark; BS.1770 exact",
        verifier=_verify_psychoacoustic_bark_mastering,
    ),
    ScientificKernelSpec(
        kernel_id="audio_engine.spectral_voice_restoration",
        module_path=f"{_AUDIO}.spectral_voice_restoration",
        family="audio_engine",
        invariant="WOLA perfect reconstruction; MMSE-LSA improves SNR > 3 dB",
        verifier=_verify_spectral_voice_restoration,
    ),
    ScientificKernelSpec(
        kernel_id="audio_engine.spine_lineage",
        module_path=f"{_AUDIO}.spine_lineage",
        family="audio_engine",
        invariant="RFC 6962 inclusion proofs verify; forged leaf / wrong tree size refused",
        verifier=_verify_spine_lineage,
    ),
    ScientificKernelSpec(
        kernel_id="audio_engine.stereo_hpss",
        module_path=f"{_AUDIO}.stereo_hpss",
        family="audio_engine",
        invariant="H + P reconstructs the mixture exactly; mid/side round-trip exact",
        verifier=_verify_stereo_hpss,
    ),
    ScientificKernelSpec(
        kernel_id="audio_engine.wiener_denoise",
        module_path=f"{_AUDIO}.wiener_denoise",
        family="audio_engine",
        invariant="COLA unity overlap-add; Wiener SNR gain > 3 dB",
        verifier=_verify_wiener_denoise,
    ),
    ScientificKernelSpec(
        kernel_id="composition.portrait_ops",
        module_path=f"{_COMPOSITION}.portrait_ops",
        family="composition",
        invariant="portrait.refine registry deterministic and reproducible",
        verifier=_verify_portrait_ops_registry,
    ),
    ScientificKernelSpec(
        kernel_id="composition.scene_ops",
        module_path=f"{_COMPOSITION}.scene_ops",
        family="composition",
        invariant="scene.imaging registry deterministic and reproducible",
        verifier=_verify_scene_ops_registry,
    ),
)

DEFAULT_SCIENTIFIC_REGISTRY: Final[Mapping[str, ScientificKernelSpec]] = MappingProxyType(
    {spec.kernel_id: spec for spec in sorted(_SPECS, key=lambda s: s.kernel_id)}
)

SCIENTIFIC_KERNEL_IDS: Final[tuple[str, ...]] = tuple(DEFAULT_SCIENTIFIC_REGISTRY)


# --------------------------------------------------------------------------- #
# Dispatcher
# --------------------------------------------------------------------------- #


def _now_ns() -> int:
    return time.perf_counter_ns()


class OmegaAtlasScientificDispatcher:
    """Typed, deterministic registry of the OMEGA/ATLAS scientific kernels."""

    def __init__(self, registry: Mapping[str, ScientificKernelSpec] | None = None) -> None:
        specs = dict(registry) if registry is not None else dict(DEFAULT_SCIENTIFIC_REGISTRY)
        if not specs:
            raise ScientificDispatcherError("scientific registry must not be empty")
        for kernel_id, spec in specs.items():
            if spec.kernel_id != kernel_id:
                raise ScientificDispatcherError(
                    f"registry key {kernel_id!r} does not match spec id {spec.kernel_id!r}"
                )
        self._registry = MappingProxyType(dict(sorted(specs.items())))

    @property
    def registry(self) -> Mapping[str, ScientificKernelSpec]:
        return self._registry

    def kernel_ids(self) -> tuple[str, ...]:
        return tuple(self._registry)

    def module_paths(self) -> tuple[str, ...]:
        return tuple(spec.module_path for spec in self._registry.values())

    def spec(self, kernel_id: str) -> ScientificKernelSpec:
        try:
            return self._registry[kernel_id]
        except KeyError as exc:
            raise ScientificDispatcherError(f"unknown scientific kernel {kernel_id!r}") from exc

    def import_kernel(self, kernel_id: str) -> ModuleType:
        """Import and return the kernel's module (lazy: only on demand)."""
        return importlib.import_module(self.spec(kernel_id).module_path)

    def portfolio_sha256(self) -> str:
        """SHA-256 of the registry identity (ids, modules, families, invariants)."""
        h = hashlib.sha256()
        for spec in self._registry.values():
            h.update(
                canonical_verification_bytes(
                    spec.kernel_id, spec.module_path, spec.family, spec.invariant, True, {}, ""
                )
            )
        return h.hexdigest()

    def verify(
        self, kernel_id: str, *, clock_ns: Callable[[], int] | None = None
    ) -> KernelVerification:
        spec = self.spec(kernel_id)
        clock = clock_ns or _now_ns
        started = clock()
        try:
            measured = spec.verifier()
            metrics = dict(measured.metrics)
            passed = bool(measured.passed) and _finite(metrics)
            detail = measured.detail
            if not _finite(metrics):
                detail = (detail + "; " if detail else "") + "non-finite metric measured"
        except Exception as exc:  # noqa: BLE001 - a crashing kernel is a failed verification
            metrics = {"exception": 1.0}
            passed = False
            detail = f"{type(exc).__name__}: {exc}"
        digest = hashlib.sha256(
            canonical_verification_bytes(
                spec.kernel_id,
                spec.module_path,
                spec.family,
                spec.invariant,
                passed,
                metrics,
                detail,
            )
        ).hexdigest()
        return KernelVerification(
            kernel_id=spec.kernel_id,
            module_path=spec.module_path,
            family=spec.family,
            invariant=spec.invariant,
            passed=passed,
            metrics=MappingProxyType(metrics),
            detail=detail,
            digest_sha256=digest,
            elapsed_ns=max(0, clock() - started),
        )

    def verify_all(self, *, clock_ns: Callable[[], int] | None = None) -> ScientificPortfolioReport:
        clock = clock_ns or _now_ns
        started = clock()
        results = tuple(self.verify(kernel_id, clock_ns=clock) for kernel_id in self._registry)
        return ScientificPortfolioReport(results=results, elapsed_ns=max(0, clock() - started))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "creative.scientific-dispatcher/1",
            "portfolio_sha256": self.portfolio_sha256(),
            "kernels": [
                {
                    "kernel_id": spec.kernel_id,
                    "module_path": spec.module_path,
                    "family": spec.family,
                    "invariant": spec.invariant,
                }
                for spec in self._registry.values()
            ],
        }

    def describe(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))


def verify_all_scientific_kernels(
    *, clock_ns: Callable[[], int] | None = None
) -> ScientificPortfolioReport:
    """Run every registered micro-verification with the default dispatcher."""
    return OmegaAtlasScientificDispatcher().verify_all(clock_ns=clock_ns)
