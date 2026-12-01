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
            process.update(1.0)
        assert process.is_rejected
        assert process.e_value >= 20.0

    def test_no_rejection_under_null(self) -> None:
        process = EProcess(mu0=0.5, alpha=0.05)
        for _ in range(10):
            process.update(0.5)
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
            process.update(1.5)
        with pytest.raises(ValueError):
            process.update(True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            process.update(float("inf"))
        # The fraction is derived, never supplied: a caller cannot inject one
        # that has already seen the current sample.
        with pytest.raises(TypeError):
            process.update(0.5, 0.5)  # type: ignore[call-arg]
        # An out-of-interval fraction is clipped into the Ville band instead of
        # being allowed to drive a factor non-positive.
        assert process.clip_lambda(-5.0) == pytest.approx(-0.99 / 0.5)
        assert process.clip_lambda(50.0) == pytest.approx(0.99 / 0.5)
        with pytest.raises(ValueError, match="lam must be finite"):
            process.clip_lambda(float("inf"))
        with pytest.raises(ValueError, match="lam must be a number"):
            process.clip_lambda(True)  # type: ignore[arg-type]

    def test_a_derived_fraction_is_the_only_way_in(self) -> None:
        """Predictability is structural, not a convention the caller must honour."""
        process = EProcess(mu0=0.5, alpha=0.1)
        process.update(1.0)
        assert process.observations == 1
        # ``lam`` was removed from the signature: an externally computed
        # fraction may have peeked at X_t, which would void Ville's bound.
        with pytest.raises(TypeError):
            process.update(1.0, 0.9)  # type: ignore[call-arg]
        assert process.observations == 1

    def test_a_subclass_strategy_sees_only_the_past(self) -> None:
        seen: list[int] = []

        class Recorder(EProcess):
            def predictable_lambda(self) -> float:
                seen.append(self.observations)
                return super().predictable_lambda()

        process = Recorder(mu0=0.5, alpha=0.1)
        process.update(1.0)
        process.update(1.0)
        # The override runs before each observation is folded in, so a strategy
        # can never be handed the sample it is betting on.
        assert seen == [0, 1]

    def test_predictable_lambda_uses_only_past_observations(self) -> None:
        process = EProcess(mu0=0.3, alpha=0.1)
        # With no history the fraction is a fixed, clipped default.
        assert process.predictable_lambda() == pytest.approx(0.5)
        for _ in range(20):
            process.update(0.9)
        assert process.observations == 20
        # After seeing only high values, the plug-in fraction is positive.
        assert process.predictable_lambda() > 0.0
        assert process.is_rejected
        for _ in range(20):
            process.update(0.9)
        # The automatic fraction keeps every factor strictly positive.
        assert process.e_value > 0.0

    def test_automatic_fraction_rejects_a_shifted_stream(self) -> None:
        process = EProcess(mu0=0.5, alpha=0.05)
        for _ in range(200):
            process.update(1.0)
        assert process.is_rejected
        assert process.e_value >= process.threshold


class TestBoundedSupport:
    def test_empirical_bernstein_respects_its_bound(self) -> None:
        sequence = EmpiricalBernsteinCS(alpha=0.05, bound=3.0)
        assert sequence.bound == 3.0
        for value in (0.0, 1.5, 3.0):
            lower, upper = sequence.update(value)
            assert 0.0 <= lower <= upper <= 3.0
        with pytest.raises(ValueError, match=r"x must be in \[0, 3.0\]"):
            sequence.update(3.5)
        with pytest.raises(ValueError, match=r"x must be in \[0, 3.0\]"):
            sequence.update(-0.1)
        with pytest.raises(ValueError, match="bound must be finite"):
            EmpiricalBernsteinCS(bound=float("inf"))
