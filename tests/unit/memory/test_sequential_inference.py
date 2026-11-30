"""Unit tests for anytime-valid sequential inference (Wave 5)."""

from __future__ import annotations

import pytest

from nexus_ai_agent.memory.sequential_inference import EmpiricalBernsteinCS, EProcess


class TestEmpiricalBernsteinCS:
    def test_sequence_narrows(self) -> None:
        sequence = EmpiricalBernsteinCS(alpha=0.05)
        lower, upper = sequence.update(0.5)
        assert 0.0 <= lower <= 0.5 <= upper <= 1.0
        for _ in range(500):
            lower, upper = sequence.update(0.5)
        assert sequence.n == 501
        assert lower <= 0.5 <= upper
        assert (upper - lower) < 1.0

    def test_validation(self) -> None:
        with pytest.raises(ValueError):
            EmpiricalBernsteinCS(alpha=0.0)
        with pytest.raises(ValueError):
            EmpiricalBernsteinCS(alpha=1.0)
        with pytest.raises(ValueError):
            EmpiricalBernsteinCS(alpha=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            EmpiricalBernsteinCS(bound=0.0)
        with pytest.raises(ValueError):
            EmpiricalBernsteinCS(bound=True)  # type: ignore[arg-type]
        sequence = EmpiricalBernsteinCS()
        with pytest.raises(ValueError):
            sequence.update(1.5)
        with pytest.raises(ValueError):
            sequence.update(-0.1)
        with pytest.raises(ValueError):
            sequence.update(True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            sequence.update(float("inf"))


class TestEProcess:
    def test_rejection(self) -> None:
        process = EProcess(mu0=0.5, alpha=0.05)
        assert process.threshold == pytest.approx(20.0)
        assert not process.is_rejected
        for _ in range(30):
            process.update(1.0, 0.5)
        assert process.is_rejected
        assert process.e_value >= 20.0

    def test_no_rejection_under_null(self) -> None:
        process = EProcess(mu0=0.5, alpha=0.05)
        for _ in range(10):
            process.update(0.5, 0.5)
        assert process.e_value == pytest.approx(1.0)
        assert not process.is_rejected

    def test_validation(self) -> None:
        with pytest.raises(ValueError):
            EProcess(mu0=0.0)
        with pytest.raises(ValueError):
            EProcess(mu0=1.0)
        with pytest.raises(ValueError):
            EProcess(mu0=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            EProcess(mu0=0.5, alpha=0.0)
        with pytest.raises(ValueError):
            EProcess(mu0=0.5, alpha=True)  # type: ignore[arg-type]
        process = EProcess(mu0=0.5)
        with pytest.raises(ValueError):
            process.update(1.5, 0.5)
        with pytest.raises(ValueError):
            process.update(True, 0.5)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            process.update(0.5, True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            process.update(1.0, -5.0)
        with pytest.raises(ValueError):
            process.update(float("inf"), 0.5)
