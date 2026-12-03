"""Falsifiable contract of the adjoint-kernel verdict.

The ``atlas.adjoint_inverse_cinema_solver`` kernel must accept a numerically
valid reconstruction whatever the solver's incidental stop reason, and reject a
bad reconstruction, an inaccurate Jacobian, an insufficient loss reduction and
any NaN, infinite or missing quantity.  The thresholds are statements about the
experiment (the prior perturbation and the module's own Jacobian tolerance),
not copies of the observed outcome; the reference solve is measured here and
its margins are asserted.
"""

from __future__ import annotations

import dataclasses
import inspect
import math
from collections.abc import Iterator, Mapping
from typing import Any

import numpy as np
import pytest

from nexus_ai_agent.creative.atlas import adjoint_inverse_cinema_solver as aic
from nexus_ai_agent.creative.catalog_runtime_closure import omega_atlas_unified_dispatcher as od

KERNEL = "atlas.adjoint_inverse_cinema_solver"


def _solve() -> tuple[aic.InverseCinemaReconstructionReport, float]:
    """Run exactly the experiment the kernel runs; return its report and Jacobian error."""
    theta = np.array(aic.DEFAULT_PRIOR, dtype=np.float64)
    lower, upper = (np.asarray(b, dtype=np.float64) for b in aic.PARAMETER_BOUNDS)
    prior = np.clip(theta + od.ADJOINT_PRIOR_PERTURBATION, lower, upper)
    jacobian_error = float(aic.verify_adjoint_jacobian_accuracy(theta, step=1e-6))
    observation, _vis = aic.render_differentiable_scene_observation(theta)
    report = aic.solve_inverse_cinema_parameters(
        observation, prior=prior, ground_truth=theta, max_iterations=120
    )
    return report, jacobian_error


@pytest.fixture(scope="module")
def reference() -> Iterator[tuple[aic.InverseCinemaReconstructionReport, float]]:
    yield _solve()


def _verdict(
    report: aic.InverseCinemaReconstructionReport,
    jacobian_error: float,
    override: Mapping[str, Any] | None = None,
) -> tuple[bool, dict[str, float]]:
    kwargs: dict[str, Any] = {
        "jacobian_error": jacobian_error,
        "jacobian_tolerance": float(aic.JACOBIAN_TOLERANCE),
        "parameter_rmse": float(report.parameter_rmse),
        "initial_loss": float(report.initial_loss),
        "final_loss": float(report.final_loss),
    }
    kwargs.update(override or {})
    return od.adjoint_reconstruction_verdict(**kwargs)


def _patched_solver(monkeypatch: pytest.MonkeyPatch, **override: Any) -> None:
    real = aic.solve_inverse_cinema_parameters

    def fake(*args: Any, **kwargs: Any) -> aic.InverseCinemaReconstructionReport:
        return dataclasses.replace(real(*args, **kwargs), **override)

    monkeypatch.setattr(aic, "solve_inverse_cinema_parameters", fake)


# --------------------------------------------------------------------------- #
# The reference solve: accepted with margin, whatever the stop reason
# --------------------------------------------------------------------------- #
def test_the_stop_reason_is_not_an_input_of_the_verdict() -> None:
    parameters = inspect.signature(od.adjoint_reconstruction_verdict).parameters
    assert "converged" not in parameters
    assert set(parameters) == {
        "jacobian_error",
        "jacobian_tolerance",
        "parameter_rmse",
        "initial_loss",
        "final_loss",
    }


def test_kernel_reports_whatever_stop_reason_the_solver_reached(
    reference: tuple[aic.InverseCinemaReconstructionReport, float],
) -> None:
    report, jacobian_error = reference
    passed, metrics = _verdict(report, jacobian_error)
    assert passed, metrics
    # Margins of the reference solve against each threshold, so a threshold can
    # never drift onto the measured value unnoticed.
    assert jacobian_error < float(aic.JACOBIAN_TOLERANCE) / 100.0
    assert metrics["parameter_rmse"] < 0.75 * od.ADJOINT_RMSE_MAX
    assert metrics["loss_reduction"] > 2.0 * od.ADJOINT_MIN_LOSS_REDUCTION
    # The kernel's own verdict agrees, and it reports the stop reason it saw.
    measured = od._verify_adjoint_inverse_cinema_solver()  # noqa: SLF001
    assert measured.passed
    assert measured.metrics["converged"] == float(report.converged)
    assert math.isclose(measured.metrics["parameter_rmse"], metrics["parameter_rmse"])


def test_kernel_accepts_a_valid_reconstruction_whose_solver_did_not_flag_convergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The exact failure mode seen on a CI runner: identical reconstruction, stop
    # reason False because the LM loop left through the damping cap.
    _patched_solver(monkeypatch, converged=False)
    measured = od._verify_adjoint_inverse_cinema_solver()  # noqa: SLF001
    assert measured.passed, dict(measured.metrics)
    assert measured.metrics["converged"] == 0.0
    verification = od.OmegaAtlasScientificDispatcher().verify(KERNEL)
    assert verification.passed, verification.detail


def test_kernel_accepts_a_valid_reconstruction_whose_solver_did_flag_convergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patched_solver(monkeypatch, converged=True)
    assert od._verify_adjoint_inverse_cinema_solver().passed  # noqa: SLF001


# --------------------------------------------------------------------------- #
# Rejections
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "override",
    [
        {"parameter_rmse": None},  # recovery never measured
        {"parameter_rmse": float("nan")},
        {"parameter_rmse": float("inf")},
        {"parameter_rmse": od.ADJOINT_RMSE_MAX},  # learned nothing: strict inequality
        {"parameter_rmse": 0.5},
        {"jacobian_error": float("nan")},
        {"jacobian_error": float("inf")},
        {"jacobian_error": 1e-3},
        {"jacobian_error": float(aic.JACOBIAN_TOLERANCE)},  # at the bar is over the bar
        {"jacobian_tolerance": 0.0},
        {"jacobian_tolerance": float("nan")},
        {"jacobian_tolerance": float("inf")},
        {"initial_loss": float("nan")},
        {"initial_loss": float("inf")},
        {"final_loss": float("nan")},
        {"final_loss": float("inf")},
        {"final_loss": 0.0},  # degenerate: the ratio is undefined
        {"final_loss": 1e-3},  # ~316x: under three orders of magnitude
        {"final_loss": 1.0},  # loss grew: reduction < 1
    ],
)
def test_verdict_rejects_every_degenerate_or_insufficient_reading(
    reference: tuple[aic.InverseCinemaReconstructionReport, float], override: dict[str, Any]
) -> None:
    report, jacobian_error = reference
    passed, metrics = _verdict(report, jacobian_error, override)
    assert passed is False, (override, metrics)


def test_verdict_accepts_the_threshold_boundary_by_its_stated_relation() -> None:
    # rmse strictly below the bar, reduction at or above it, Jacobian strictly below it.
    passed, _ = od.adjoint_reconstruction_verdict(
        jacobian_error=1e-7,
        jacobian_tolerance=1e-6,
        parameter_rmse=0.0999,
        initial_loss=1000.0,
        final_loss=1.0,
    )
    assert passed
    passed, _ = od.adjoint_reconstruction_verdict(
        jacobian_error=1e-7,
        jacobian_tolerance=1e-6,
        parameter_rmse=0.0999,
        initial_loss=999.0,
        final_loss=1.0,
    )
    assert passed is False


@pytest.mark.parametrize(
    "override",
    [
        {"converged": True, "parameter_rmse": 0.5},  # a confident but wrong solve
        {"converged": False, "parameter_rmse": 0.5},
        {"converged": True, "final_loss": 1e-2},  # ~32x reduction: insufficient
        {"converged": True, "parameter_rmse": float("nan")},
        {"converged": True, "initial_loss": float("inf")},
        {"converged": True, "parameter_rmse": None},  # the kernel cannot even read it
    ],
)
def test_kernel_rejects_a_bad_reconstruction_whatever_the_stop_reason(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, Any]
) -> None:
    _patched_solver(monkeypatch, **override)
    verification = od.OmegaAtlasScientificDispatcher().verify(KERNEL)
    assert verification.passed is False, dict(verification.metrics)
    assert KERNEL in od.verify_all_scientific_kernels().failed_kernel_ids


def test_kernel_rejects_an_inaccurate_jacobian(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aic, "verify_adjoint_jacobian_accuracy", lambda *a, **k: 1e-3)
    verification = od.OmegaAtlasScientificDispatcher().verify(KERNEL)
    assert verification.passed is False
    assert verification.metrics["jacobian_error"] == 1e-3


def test_kernel_rejects_a_non_finite_metric_as_non_finite(monkeypatch: pytest.MonkeyPatch) -> None:
    _patched_solver(monkeypatch, parameter_rmse=float("nan"))
    verification = od.OmegaAtlasScientificDispatcher().verify(KERNEL)
    assert verification.passed is False
    assert "non-finite metric measured" in verification.detail


# --------------------------------------------------------------------------- #
# Threshold provenance
# --------------------------------------------------------------------------- #
def test_thresholds_state_the_experiment_not_the_observed_outcome(
    reference: tuple[aic.InverseCinemaReconstructionReport, float],
) -> None:
    report, _ = reference
    assert od.ADJOINT_PRIOR_PERTURBATION == 0.1
    assert od.ADJOINT_RMSE_MAX == od.ADJOINT_PRIOR_PERTURBATION
    assert od.ADJOINT_MIN_LOSS_REDUCTION == 1000.0
    assert float(aic.JACOBIAN_TOLERANCE) == 1e-6
    # A solver that learned nothing returns the prior it was given: its rmse
    # against the truth is the prior perturbation itself (at the bar, so the
    # strict inequality rejects it) or less where the box clipped the prior,
    # and its loss never fell -- so the reduction bar rejects it regardless.
    theta = np.array(aic.DEFAULT_PRIOR, dtype=np.float64)
    lower, upper = (np.asarray(b, dtype=np.float64) for b in aic.PARAMETER_BOUNDS)
    prior = np.clip(theta + od.ADJOINT_PRIOR_PERTURBATION, lower, upper)
    do_nothing_rmse = float(np.sqrt(np.mean((prior - theta) ** 2)))
    assert do_nothing_rmse <= od.ADJOINT_RMSE_MAX + 1e-12
    do_nothing, _ = od.adjoint_reconstruction_verdict(
        jacobian_error=0.0,
        jacobian_tolerance=float(aic.JACOBIAN_TOLERANCE),
        parameter_rmse=do_nothing_rmse,
        initial_loss=1.0,
        final_loss=1.0,
    )
    assert do_nothing is False
    # The measured outcome is nowhere near the thresholds it is judged against.
    assert not math.isclose(report.parameter_rmse, od.ADJOINT_RMSE_MAX, rel_tol=0.1)
    assert not math.isclose(
        report.initial_loss / report.final_loss, od.ADJOINT_MIN_LOSS_REDUCTION, rel_tol=0.1
    )
