"""Unit tests for the Pearl 3-step counterfactual engine (Wave 4)."""

from __future__ import annotations

import pytest

from nexus_ai_agent.memory.causal_graph import CausalDAG
from nexus_ai_agent.memory.counterfactual_engine import (
    CounterfactualEngine,
    CounterfactualVerdict,
    LinearGaussianSCM,
)


def _engine() -> CounterfactualEngine:
    dag = CausalDAG(("X", "Y"), (("X", "Y"),))
    scm = LinearGaussianSCM(
        nodes=("X", "Y"),
        coefficients={"X": {}, "Y": {"X": 2.0}},
        noise_variances={"X": 1.0, "Y": 1.0},
        topological_order=("X", "Y"),
    )
    return CounterfactualEngine(scm, dag)


class TestLinearGaussianSCM:
    def test_validation(self) -> None:
        with pytest.raises(ValueError):
            LinearGaussianSCM(nodes=(), coefficients={}, noise_variances={}, topological_order=())
        with pytest.raises(ValueError):
            LinearGaussianSCM(
                nodes=("A", "A"), coefficients={}, noise_variances={}, topological_order=("A", "A")
            )
        with pytest.raises(ValueError):
            LinearGaussianSCM(
                nodes=("A", "B"), coefficients={}, noise_variances={}, topological_order=("A",)
            )
        with pytest.raises(ValueError):
            LinearGaussianSCM(
                nodes=("A", "B"),
                coefficients={"B": {"Z": 1.0}},
                noise_variances={},
                topological_order=("A", "B"),
            )
        with pytest.raises(ValueError):
            LinearGaussianSCM(
                nodes=("A", "B"),
                coefficients={"A": {"B": 1.0}},
                noise_variances={},
                topological_order=("A", "B"),
            )
        with pytest.raises(ValueError):
            LinearGaussianSCM(
                nodes=("A", "B"),
                coefficients={"B": {"A": True}},
                noise_variances={},
                topological_order=("A", "B"),
            )  # type: ignore[dict-item]
        with pytest.raises(ValueError):
            LinearGaussianSCM(
                nodes=("A", "B"),
                coefficients={"B": {"A": float("inf")}},
                noise_variances={},
                topological_order=("A", "B"),
            )
        with pytest.raises(ValueError):
            LinearGaussianSCM(
                nodes=("A", "B"),
                coefficients={},
                noise_variances={"A": 0.0},
                topological_order=("A", "B"),
            )


class TestCounterfactualEngine:
    def test_estimated(self) -> None:
        result = _engine().infer_counterfactual({"X": 1.0, "Y": 2.0}, {"X": 3.0}, "Y", 100)
        assert result.verdict is CounterfactualVerdict.ESTIMATED
        assert result.mu_y == pytest.approx(7.0)
        # Abduction: prior 1, unit noise -> gain 0.5, so the Joseph posterior
        # for the observed Y is 0.5*1*0.5 + 0.5*1*0.5 = 0.5.  X is pinned by
        # do(X=3), so no structural variance reaches Y on top of that.
        assert result.sigma2_y == pytest.approx(0.5)
        assert 0.0 <= result.pns_lower <= result.pns_upper <= 1.0

    def test_abstain_insufficient_evidence(self) -> None:
        result = _engine().infer_counterfactual({"X": 1.0}, {"X": 3.0}, "Y", 5)
        assert result.verdict is CounterfactualVerdict.ABSTAIN_INSUFFICIENT_EVIDENCE

    def test_unidentifiable_without_adjustment(self) -> None:
        dag = CausalDAG(("X", "Y", "Z"), (("Z", "X"), ("Z", "Y"), ("X", "Y")))
        scm = LinearGaussianSCM(
            nodes=("X", "Y", "Z"),
            coefficients={"Z": {}, "X": {"Z": 1.0}, "Y": {"X": 1.0, "Z": 1.0}},
            noise_variances={"Z": 1.0, "X": 1.0, "Y": 1.0},
            topological_order=("Z", "X", "Y"),
        )
        engine = CounterfactualEngine(scm, dag)
        result = engine.infer_counterfactual({"Z": 1.0}, {"X": 2.0}, "Y", 100)
        assert result.verdict is CounterfactualVerdict.UNIDENTIFIABLE
        identified = engine.infer_counterfactual(
            {"Z": 1.0}, {"X": 2.0}, "Y", 100, adjustment_set={"Z"}
        )
        assert identified.verdict is CounterfactualVerdict.ESTIMATED
        invalid = engine.infer_counterfactual(
            {"Z": 1.0}, {"X": 2.0}, "Y", 100, adjustment_set=set()
        )
        assert invalid.verdict is CounterfactualVerdict.UNIDENTIFIABLE

    def test_no_intervention(self) -> None:
        result = _engine().infer_counterfactual({"X": 1.0, "Y": 2.0}, {}, "Y", 100)
        assert result.verdict is CounterfactualVerdict.ESTIMATED

    def test_validation(self) -> None:
        engine = _engine()
        with pytest.raises(ValueError):
            engine.infer_counterfactual({"X": 1.0}, {"X": 3.0}, "Z", 100)
        with pytest.raises(ValueError):
            engine.infer_counterfactual({"Z": 1.0}, {"X": 3.0}, "Y", 100)
        with pytest.raises(ValueError):
            engine.infer_counterfactual({"X": 1.0}, {"Z": 3.0}, "Y", 100)
        with pytest.raises(ValueError):
            engine.infer_counterfactual({"X": 1.0}, {"X": 3.0}, "Y", -1)
        with pytest.raises(ValueError):
            engine.infer_counterfactual({"X": 1.0}, {"X": 3.0}, "Y", True)  # type: ignore[arg-type]

    def test_constructor_validation(self) -> None:
        dag = CausalDAG(("X", "Y"), (("X", "Y"),))
        scm = LinearGaussianSCM(
            nodes=("X", "Y"),
            coefficients={"X": {}, "Y": {"X": 2.0}},
            noise_variances={"X": 1.0, "Y": 1.0},
            topological_order=("X", "Y"),
        )
        with pytest.raises(TypeError):
            CounterfactualEngine("x", dag)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            CounterfactualEngine(scm, "x")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CounterfactualEngine(scm, dag, min_samples=0)
        with pytest.raises(ValueError):
            CounterfactualEngine(scm, dag, min_samples=True)  # type: ignore[arg-type]
        other_dag = CausalDAG(("A", "B"), (("A", "B"),))
        with pytest.raises(ValueError):
            CounterfactualEngine(scm, other_dag)
