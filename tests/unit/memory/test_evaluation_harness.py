"""Unit tests for the evaluation harness (Wave 5)."""

from __future__ import annotations

import pytest

from nexus_ai_agent.memory.evaluation_harness import (
    brier_score,
    calibration_report,
    counterfactual_coverage,
    expected_calibration_error,
    strategy_regret,
)


class TestEvaluationHarness:
    def test_brier_perfect_and_worst(self) -> None:
        assert brier_score([1.0, 0.0], [1.0, 0.0]) == pytest.approx(0.0)
        assert brier_score([0.0, 1.0], [1.0, 0.0]) == pytest.approx(1.0)

    def test_ece(self) -> None:
        assert expected_calibration_error([0.9, 0.1], [1.0, 0.0]) == pytest.approx(0.1)
        assert expected_calibration_error([0.5, 0.5], [1.0, 0.0]) == pytest.approx(0.0)

    def test_coverage(self) -> None:
        assert counterfactual_coverage([0.0, 0.0], [1.0, 1.0], [0.5, 0.5]) == pytest.approx(1.0)
        assert counterfactual_coverage([0.0, 0.0], [0.4, 0.4], [0.5, 0.5]) == pytest.approx(0.0)

    def test_regret(self) -> None:
        assert strategy_regret([1.0, 1.0], [2.0, 2.0]) == pytest.approx(2.0)
        assert strategy_regret([2.0], [2.0]) == pytest.approx(0.0)

    def test_calibration_report(self) -> None:
        report = calibration_report(
            [0.9, 0.1], [1.0, 0.0], [0.0, 0.0], [1.0, 1.0], [1.0, 1.0], [2.0, 2.0]
        )
        assert report.n == 2
        assert report.brier == pytest.approx(0.01)
        assert report.coverage == pytest.approx(1.0)
        assert report.regret == pytest.approx(2.0)

    def test_validation(self) -> None:
        with pytest.raises(ValueError):
            brier_score([], [])
        with pytest.raises(ValueError):
            brier_score([0.5], [1.0, 0.0])
        with pytest.raises(ValueError):
            brier_score([1.5], [1.0])
        with pytest.raises(ValueError):
            brier_score([True], [1.0])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            brier_score([0.5], [True])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            expected_calibration_error([0.5], [1.0], n_bins=0)
        with pytest.raises(ValueError):
            expected_calibration_error([0.5], [1.0], n_bins=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            counterfactual_coverage([], [], [])
        with pytest.raises(ValueError):
            counterfactual_coverage([0.0], [1.0, 1.0], [0.5])
        with pytest.raises(ValueError):
            counterfactual_coverage([1.0], [0.0], [0.5])
        with pytest.raises(ValueError):
            strategy_regret([], [])
        with pytest.raises(ValueError):
            strategy_regret([1.0], [1.0, 2.0])
