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
        # Abduction against the *transfer* rows (M = [[1, 0], [2, 1]]) recovers
        # the exact disturbances: eps_X = 1, eps_Y = Y - 2X = 0.  So the
        # counterfactual is exactly 2 * 3 + 0.
        assert result.mu_y == pytest.approx(6.0, abs=1e-4)
        # The evidence pins both disturbances, so almost no structural variance
        # reaches Y on top of the surgery (a tiny numerical ridge remains).
        assert result.sigma2_y == pytest.approx(0.0, abs=1e-4)
        assert 0.0 <= result.pns_lower <= result.pns_upper <= 1.0

    def test_pns_bounds_are_not_degenerate_when_the_treatment_raises_the_outcome(
        self,
    ) -> None:
        """``p_1`` and ``p_0`` must come from two different regimes.

        The pre-fix engine evaluated both tails with the *active* mean, so
        ``pns_lower`` was identically zero no matter what the data said.
        """
        dag = CausalDAG(("T", "Y"), (("T", "Y"),))
        scm = LinearGaussianSCM(
            nodes=("T", "Y"),
            coefficients={"T": {}, "Y": {"T": 1.0}},
            noise_variances={"T": 1.0, "Y": 4.0},
            topological_order=("T", "Y"),
        )
        engine = CounterfactualEngine(scm, dag)
        result = engine.infer_counterfactual({}, {"T": 3.0}, "Y", 1000, threshold=1.0)
        assert result.verdict is CounterfactualVerdict.ESTIMATED
        assert result.mu_y == pytest.approx(3.0)
        assert result.mu_y_baseline == pytest.approx(0.0)
        assert result.p_active > result.p_baseline
        assert result.pns_lower == pytest.approx(result.p_active - result.p_baseline)
        assert result.pns_upper == pytest.approx(min(result.p_active, 1.0 - result.p_baseline))
        assert result.pns_lower > 0.0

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


class TestAnalyticCovariance:
    """Finding 7: ``M_do P+ M_do^T``, cross terms included."""

    def _diamond(self) -> tuple[CounterfactualEngine, dict[str, float]]:
        coefficients = {"U": {}, "X1": {"U": 0.8}, "X2": {"U": -0.5}}
        coefficients["Y"] = {"X1": 1.3, "X2": 0.7}
        dag = CausalDAG(
            ("U", "X1", "X2", "Y"),
            (("U", "X1"), ("U", "X2"), ("X1", "Y"), ("X2", "Y")),
        )
        scm = LinearGaussianSCM(
            nodes=("U", "X1", "X2", "Y"),
            coefficients=coefficients,
            noise_variances={"U": 1.0, "X1": 0.5, "X2": 0.9, "Y": 0.2},
            topological_order=("U", "X1", "X2", "Y"),
        )
        return CounterfactualEngine(scm, dag), coefficients

    def test_diamond_cross_covariance_is_included(self) -> None:
        engine, coefficients = self._diamond()
        n_samples = 1000
        inflation = 1.0 + 1.0 / n_samples
        var_u = 1.0 * inflation
        var_e1 = 0.5 * inflation
        var_e2 = 0.9 * inflation
        var_ey = 0.2 * inflation
        b1 = coefficients["Y"]["X1"]
        b2 = coefficients["Y"]["X2"]
        a1 = coefficients["X1"]["U"]
        a2 = coefficients["X2"]["U"]
        var_x1 = a1 * a1 * var_u + var_e1
        var_x2 = a2 * a2 * var_u + var_e2
        cov_x1x2 = a1 * a2 * var_u
        expected = b1 * b1 * var_x1 + b2 * b2 * var_x2 + 2.0 * b1 * b2 * cov_x1x2 + var_ey
        # The pre-fix recursion summed the diagonal variances only.
        naive = b1 * b1 * var_x1 + b2 * b2 * var_x2 + var_ey
        # The bug this pins is large enough that the two cannot be confused.
        assert abs(expected - naive) > 0.5

        result = engine.infer_counterfactual({}, {}, "Y", n_samples)
        assert result.sigma2_y == pytest.approx(expected, rel=1e-12)

    def test_matrix_identity_holds_under_evidence_and_surgery(self) -> None:
        engine, _ = self._diamond()
        n_samples = 500
        evidence = {"U": 0.3}
        posterior_mean, posterior_cov = engine.abduct(evidence, n_samples)
        after_evidence = engine.infer_counterfactual(
            evidence, {}, "Y", n_samples, adjustment_set={"U"}
        )
        plain_transfer = engine.transfer_matrix()
        assert after_evidence.mu_y == pytest.approx(
            float((plain_transfer @ posterior_mean)[3]), rel=1e-12
        )
        assert after_evidence.sigma2_y == pytest.approx(
            float((plain_transfer @ posterior_cov @ plain_transfer.T)[3, 3]), rel=1e-12
        )
        # Surgery on X1: M_do cuts X1's row and column, so X1's disturbance can
        # no longer leak into Y, but X1's *value* still propagates through it.
        surgery = engine.transfer_matrix({"X1"})
        after_surgery = engine.infer_counterfactual(
            evidence, {"X1": 2.0}, "Y", n_samples, adjustment_set={"U"}
        )
        assert after_surgery.sigma2_y == pytest.approx(
            float((surgery @ posterior_cov @ surgery.T)[3, 3]), rel=1e-12
        )
        assert surgery[1, 1] == 0.0
        assert surgery[3, 1] == 0.0

    def test_chain_z_to_x_to_y_matches_the_matrix_formula(self) -> None:
        dag = CausalDAG(("Z", "X", "Y"), (("Z", "X"), ("X", "Y")))
        scm = LinearGaussianSCM(
            nodes=("Z", "X", "Y"),
            coefficients={"Z": {}, "X": {"Z": 1.5}, "Y": {"X": -2.0}},
            noise_variances={"Z": 1.0, "X": 0.25, "Y": 0.75},
            topological_order=("Z", "X", "Y"),
        )
        engine = CounterfactualEngine(scm, dag)
        n_samples = 200
        evidence = {"Z": 1.0, "Y": 3.0}
        mean, cov = engine.abduct(evidence, n_samples)
        transfer = engine.transfer_matrix()
        result = engine.infer_counterfactual(evidence, {}, "Y", n_samples)
        assert result.mu_y == pytest.approx(float((transfer @ mean)[2]), rel=1e-12)
        assert result.sigma2_y == pytest.approx(
            float((transfer @ cov @ transfer.T)[2, 2]), rel=1e-12
        )

    def test_multi_treatment_unidentifiable_abstains(self) -> None:
        """Finding 8: *every* treatment must pass the back-door check."""
        dag = CausalDAG(
            ("Z", "X", "W", "Y"),
            (("Z", "X"), ("Z", "Y"), ("X", "Y"), ("W", "Y")),
        )
        scm = LinearGaussianSCM(
            nodes=("Z", "X", "W", "Y"),
            coefficients={"Z": {}, "X": {"Z": 1.0}, "W": {}, "Y": {"X": 1.0, "Z": 1.0, "W": 1.0}},
            noise_variances={"Z": 1.0, "X": 1.0, "W": 1.0, "Y": 1.0},
            topological_order=("Z", "X", "W", "Y"),
        )
        engine = CounterfactualEngine(scm, dag)
        result = engine.infer_counterfactual({}, {"X": 1.0, "W": 2.0}, "Y", 100)
        assert result.verdict is CounterfactualVerdict.UNIDENTIFIABLE
        assert "X" in result.reason
        identified = engine.infer_counterfactual(
            {"Z": 1.0},
            {"X": 1.0, "W": 2.0},
            "Y",
            100,
            adjustment_set={"Z"},
        )
        assert identified.verdict is CounterfactualVerdict.ESTIMATED

    def test_adjustment_values_join_the_abduction(self) -> None:
        """Finding 5.4/5.5: observed adjustment variables condition the abduction."""
        engine, _ = self._diamond()
        without = engine.infer_counterfactual({}, {"X1": 1.0}, "Y", 200, adjustment_set={"U"})
        with_values = engine.infer_counterfactual(
            {},
            {"X1": 1.0},
            "Y",
            200,
            adjustment_set={"U"},
            adjustment_values={"U": 1.0},
        )
        assert without.mu_y == pytest.approx(0.7 * 0.0 + 1.3 * 1.0)
        assert with_values.mu_y == pytest.approx(0.7 * (-0.5) + 1.3 * 1.0)
        assert with_values.sigma2_y < without.sigma2_y

    def test_threshold_must_be_finite(self) -> None:
        engine, _ = self._diamond()
        with pytest.raises(ValueError, match="threshold must be finite"):
            engine.infer_counterfactual({}, {"X1": 1.0}, "Y", 100, threshold=float("inf"))
        with pytest.raises(ValueError, match="threshold must be a number"):
            engine.infer_counterfactual({}, {"X1": 1.0}, "Y", 100, threshold=True)  # type: ignore[arg-type]

    def test_abduct_rejects_a_non_positive_sample_count(self) -> None:
        engine, _ = self._diamond()
        with pytest.raises(ValueError, match="n_samples must be a positive int"):
            engine.abduct({}, 0)
        with pytest.raises(ValueError, match="unknown intervention node"):
            engine.transfer_matrix({"nope"})


class TestNonFiniteModelParameters:
    """P1-7: NaN/inf must be refused at the model boundary, never propagated."""

    @staticmethod
    def _scm(variance: float) -> LinearGaussianSCM:
        return LinearGaussianSCM(
            nodes=("X", "Y"),
            coefficients={"X": {}, "Y": {"X": 2.0}},
            noise_variances={"X": 1.0, "Y": variance},
            topological_order=("X", "Y"),
        )

    @pytest.mark.parametrize("variance", [float("nan"), float("inf"), float("-inf")])
    def test_a_non_finite_noise_variance_is_refused(self, variance: float) -> None:
        with pytest.raises(ValueError, match="must be finite and > 0"):
            self._scm(variance)

    @pytest.mark.parametrize("variance", [True, "1.0", None])
    def test_a_non_numeric_noise_variance_is_refused(self, variance: object) -> None:
        with pytest.raises(ValueError, match="must be > 0"):
            LinearGaussianSCM(
                nodes=("X", "Y"),
                coefficients={"X": {}, "Y": {"X": 2.0}},
                noise_variances={"X": 1.0, "Y": variance},  # type: ignore[dict-item]
                topological_order=("X", "Y"),
            )

    def test_a_nan_evidence_value_is_refused(self) -> None:
        with pytest.raises(ValueError, match="must be finite"):
            _engine().infer_counterfactual({"X": float("nan")}, {"X": 1.0}, "Y", 100)

    def test_a_nan_intervention_value_is_refused(self) -> None:
        with pytest.raises(ValueError, match="must be finite"):
            _engine().infer_counterfactual({"X": 1.0}, {"X": float("inf")}, "Y", 100)

    def test_a_non_numeric_evidence_value_is_refused(self) -> None:
        with pytest.raises(ValueError, match="must be a number"):
            _engine().infer_counterfactual({"X": "1"}, {"X": 1.0}, "Y", 100)  # type: ignore[dict-item]


class TestScmDagConsistency:
    """P1-8: identification runs on the DAG, propagation on the SCM -- same graph."""

    def test_an_scm_edge_missing_from_the_dag_is_refused(self) -> None:
        dag = CausalDAG(("X", "Y"), ())
        scm = LinearGaussianSCM(
            nodes=("X", "Y"),
            coefficients={"X": {}, "Y": {"X": 2.0}},
            noise_variances={"X": 1.0, "Y": 1.0},
            topological_order=("X", "Y"),
        )
        with pytest.raises(ValueError, match="do not match the DAG edges"):
            CounterfactualEngine(scm, dag)

    def test_a_dag_edge_missing_from_the_scm_is_refused(self) -> None:
        dag = CausalDAG(("X", "Y"), (("X", "Y"),))
        scm = LinearGaussianSCM(
            nodes=("X", "Y"),
            coefficients={"X": {}, "Y": {}},
            noise_variances={"X": 1.0, "Y": 1.0},
            topological_order=("X", "Y"),
        )
        with pytest.raises(ValueError, match="do not match the DAG edges"):
            CounterfactualEngine(scm, dag)

    def test_matching_graphs_are_accepted(self) -> None:
        engine = _engine()
        assert set(engine.structural_matrix()[1].nonzero()[0]) == {0}


class TestAdjustmentValues:
    """P1-9: adjustment values may only condition on blessed nodes."""

    @staticmethod
    def _confounded() -> CounterfactualEngine:
        # U -> X, U -> Y, X -> Y: {"U"} is the only valid back-door set.
        dag = CausalDAG(("U", "X", "Y"), (("U", "X"), ("U", "Y"), ("X", "Y")))
        scm = LinearGaussianSCM(
            nodes=("U", "X", "Y"),
            coefficients={"U": {}, "X": {"U": 1.0}, "Y": {"X": 1.5, "U": 1.0}},
            noise_variances={"U": 1.0, "X": 1.0, "Y": 1.0},
            topological_order=("U", "X", "Y"),
        )
        return CounterfactualEngine(scm, dag)

    def test_a_value_outside_the_adjustment_set_is_refused(self) -> None:
        engine = self._confounded()
        with pytest.raises(ValueError, match="outside the adjustment set"):
            engine.infer_counterfactual(
                {}, {"X": 1.0}, "Y", 100, adjustment_set={"U"}, adjustment_values={"Y": 1.0}
            )

    def test_values_without_a_declared_set_are_refused(self) -> None:
        engine = self._confounded()
        with pytest.raises(ValueError, match="require an explicit adjustment_set"):
            engine.infer_counterfactual({}, {"X": 1.0}, "Y", 100, adjustment_values={"U": 1.0})

    def test_a_value_on_the_outcome_is_refused(self) -> None:
        engine = self._confounded()
        with pytest.raises(ValueError, match="treatment or outcome"):
            engine.infer_counterfactual(
                {}, {"X": 1.0}, "Y", 100, adjustment_set={"U", "Y"}, adjustment_values={"Y": 1.0}
            )

    def test_a_non_finite_adjustment_value_is_refused(self) -> None:
        engine = self._confounded()
        with pytest.raises(ValueError, match="must be finite"):
            engine.infer_counterfactual(
                {},
                {"X": 1.0},
                "Y",
                100,
                adjustment_set={"U"},
                adjustment_values={"U": float("nan")},
            )

    def test_a_bool_adjustment_value_is_refused(self) -> None:
        engine = self._confounded()
        with pytest.raises(ValueError, match="must be a number"):
            engine.infer_counterfactual(
                {},
                {"X": 1.0},
                "Y",
                100,
                adjustment_set={"U"},
                adjustment_values={"U": True},  # type: ignore[dict-item]
            )

    def test_a_blessed_value_still_moves_the_posterior(self) -> None:
        engine = self._confounded()
        without = engine.infer_counterfactual({}, {"X": 1.0}, "Y", 200, adjustment_set={"U"})
        with_value = engine.infer_counterfactual(
            {}, {"X": 1.0}, "Y", 200, adjustment_set={"U"}, adjustment_values={"U": 1.0}
        )
        assert with_value.verdict is CounterfactualVerdict.ESTIMATED
        assert with_value.mu_y != pytest.approx(without.mu_y)
