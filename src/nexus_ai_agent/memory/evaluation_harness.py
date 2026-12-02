"""Evaluation harness: calibration and regret metrics (Wave 5).

Brier score, Expected Calibration Error (ECE), counterfactual coverage
calibration, and strategy regret — all with Kahan–Neumaier compensated
summation so long evaluation streams accumulate without drift.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

__all__ = [
    "CalibrationReport",
    "brier_score",
    "counterfactual_coverage",
    "expected_calibration_error",
    "strategy_regret",
]


@dataclass(frozen=True)
class CalibrationReport:
    """Aggregate calibration and regret verdict."""

    brier: float
    ece: float
    coverage: float
    regret: float
    n: int


def _kahan_sum(values: Iterable[float]) -> float:
    total = 0.0
    compensation = 0.0
    for value in values:
        y = float(value) - compensation
        t = total + y
        compensation = (t - total) - y
        total = t
    return total


def _require_pair(
    predictions: Sequence[float], outcomes: Sequence[float]
) -> tuple[list[float], list[float]]:
    preds = list(predictions)
    outs = list(outcomes)
    if len(preds) != len(outs) or not preds:
        raise ValueError("predictions and outcomes must be non-empty and equal length")
    for value in preds:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not (0.0 <= float(value) <= 1.0)
        ):
            raise ValueError("predictions must be in [0, 1]")
    for value in outs:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not (0.0 <= float(value) <= 1.0)
        ):
            raise ValueError("outcomes must be in [0, 1]")
    return [float(v) for v in preds], [float(v) for v in outs]


def brier_score(predictions: Sequence[float], outcomes: Sequence[float]) -> float:
    """Mean squared error between probabilistic predictions and outcomes."""
    preds, outs = _require_pair(predictions, outcomes)
    return _kahan_sum((p - o) ** 2 for p, o in zip(preds, outs, strict=True)) / len(preds)


def expected_calibration_error(
    predictions: Sequence[float], outcomes: Sequence[float], n_bins: int = 10
) -> float:
    """ECE over ``n_bins`` equal-width bins in [0, 1]."""
    if isinstance(n_bins, bool) or not isinstance(n_bins, int) or n_bins <= 0:
        raise ValueError("n_bins must be a positive int")
    preds, outs = _require_pair(predictions, outcomes)
    total = len(preds)
    ece = 0.0
    for bin_index in range(n_bins):
        low, high = bin_index / n_bins, (bin_index + 1) / n_bins
        members = [
            (p, o)
            for p, o in zip(preds, outs, strict=True)
            if (low <= p < high) or (bin_index == n_bins - 1 and p == 1.0)
        ]
        if not members:
            continue
        mean_pred = _kahan_sum(p for p, _ in members) / len(members)
        mean_out = _kahan_sum(o for _, o in members) / len(members)
        ece += (len(members) / total) * abs(mean_pred - mean_out)
    return ece


def counterfactual_coverage(
    lower_bounds: Sequence[float], upper_bounds: Sequence[float], true_values: Sequence[float]
) -> float:
    """Fraction of true values inside their predicted intervals."""
    lowers = list(lower_bounds)
    uppers = list(upper_bounds)
    truths = list(true_values)
    if not lowers or len(lowers) != len(uppers) or len(lowers) != len(truths):
        raise ValueError("bounds and true values must be non-empty and equal length")
    covered = 0
    for low, high, truth in zip(lowers, uppers, truths, strict=True):
        if float(low) > float(high):
            raise ValueError("lower bound must not exceed upper bound")
        if float(low) <= float(truth) <= float(high):
            covered += 1
    return covered / len(truths)


def strategy_regret(rewards_chosen: Sequence[float], rewards_optimal: Sequence[float]) -> float:
    """Cumulative regret: sum(optimal) - sum(chosen), Kahan-summed."""
    chosen = list(rewards_chosen)
    optimal = list(rewards_optimal)
    if not chosen or len(chosen) != len(optimal):
        raise ValueError("chosen and optimal rewards must be non-empty and equal length")
    return _kahan_sum(float(o) - float(c) for c, o in zip(chosen, optimal, strict=True))


def calibration_report(
    predictions: Sequence[float],
    outcomes: Sequence[float],
    lower_bounds: Sequence[float],
    upper_bounds: Sequence[float],
    rewards_chosen: Sequence[float],
    rewards_optimal: Sequence[float],
) -> CalibrationReport:
    """Aggregate Brier, ECE, coverage, and regret into one report."""
    return CalibrationReport(
        brier=brier_score(predictions, outcomes),
        ece=expected_calibration_error(predictions, outcomes),
        coverage=counterfactual_coverage(lower_bounds, upper_bounds, outcomes),
        regret=strategy_regret(rewards_chosen, rewards_optimal),
        n=len(list(predictions)),
    )
