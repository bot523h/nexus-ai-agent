"""Pearl's 3-step structural counterfactual engine (Wave 4).

Implements abduction (Joseph-form linear-Gaussian posterior over the exogenous
noise), action (graph surgery ``M_{do(X=x)}``), and prediction (topological
propagation of the structural equations) for a linear-Gaussian SCM, with
Fréchet–Tian–Pearl Probability-of-Necessity-and-Sufficiency bounds.

The algebra is matrix-exact.  Writing the structural model as
``X = B X + eps`` with ``B`` strictly lower triangular in topological order, the
total-effect transfer matrix is ``M = (I - B)^{-1}``, so ``X = M eps``.  Observing
an *endogenous* variable ``X_i`` is therefore a linear observation of the noise
vector with row ``M_i`` — not the unit vector ``e_i`` — and the posterior
covariance of the outcome after surgery is ``M_do P+ M_do^T``, which carries
every cross-covariance term (``2 beta_i beta_j Cov(X_i, X_j)``) exactly instead
of the diagonal-only sum a recursive variance propagation produces.

Epistemic honesty (Invariant 8): when the sample size is below ``min_samples``
or any treatment is not back-door identifiable, the engine returns
``CounterfactualVerdict.ABSTAIN_INSUFFICIENT_EVIDENCE`` / ``UNIDENTIFIABLE``
instead of a fabricated estimate.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType

import numpy as np

from nexus_ai_agent.memory.causal_graph import CausalDAG

#: Evidence in a structural counterfactual is *exact*: ``X_i = x_i`` determines
#: the disturbances, it does not measure them with the structural noise.  The
#: Kalman update therefore uses a numerical ridge (scaled to the observed noise
#: variances, so the units match) instead of ``R = diag(sigma^2)``, which would
#: bias every counterfactual toward the observational mean.
_ABDUCTION_RIDGE = 1e-6

__all__ = [
    "CounterfactualEngine",
    "CounterfactualResult",
    "CounterfactualVerdict",
    "LinearGaussianSCM",
]


class CounterfactualVerdict(str, Enum):
    """Epistemic verdict of a counterfactual query."""

    ESTIMATED = "estimated"
    ABSTAIN_INSUFFICIENT_EVIDENCE = "abstain_insufficient_evidence"
    UNIDENTIFIABLE = "unidentifiable"


@dataclass(frozen=True)
class CounterfactualResult:
    """Counterfactual outcome distribution and PNS bounds.

    ``mu_y``/``sigma2_y`` describe ``Y`` under the *active* intervention and
    ``mu_y_baseline``/``sigma2_y_baseline`` the same outcome under the baseline
    regime, so ``p_active`` and ``p_baseline`` are two genuinely different tail
    probabilities and the Tian–Pearl bounds are non-degenerate.
    """

    verdict: CounterfactualVerdict
    mu_y: float
    sigma2_y: float
    pns_lower: float
    pns_upper: float
    n_samples: int
    reason: str
    mu_y_baseline: float = 0.0
    sigma2_y_baseline: float = 0.0
    p_active: float = 0.0
    p_baseline: float = 0.0


@dataclass(frozen=True)
class LinearGaussianSCM:
    """A linear-Gaussian structural causal model.

    ``coefficients[node][parent]`` is the structural coefficient of
    ``parent`` in ``node``'s equation; ``noise_variances[node]`` is the
    exogenous noise variance.  Equations are evaluated in
    ``topological_order``.
    """

    nodes: tuple[str, ...]
    coefficients: Mapping[str, Mapping[str, float]]
    noise_variances: Mapping[str, float]
    topological_order: tuple[str, ...]

    def __post_init__(self) -> None:
        nodes = tuple(self.nodes)
        if not nodes or len(set(nodes)) != len(nodes):
            raise ValueError("nodes must be non-empty and unique")
        order = tuple(self.topological_order)
        if set(order) != set(nodes) or len(order) != len(nodes):
            raise ValueError("topological_order must cover every node exactly once")
        position = {node: index for index, node in enumerate(order)}
        frozen_coeffs: dict[str, Mapping[str, float]] = {}
        for node in nodes:
            coeffs = dict(self.coefficients.get(node, {}))
            for parent, value in coeffs.items():
                if parent not in position:
                    raise ValueError(f"unknown parent {parent!r} for node {node!r}")
                if position[parent] >= position[node]:
                    raise ValueError(
                        f"coefficient {parent!r} -> {node!r} violates topological order"
                    )
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                ):
                    raise ValueError(f"coefficient {parent!r} -> {node!r} must be finite")
            frozen_coeffs[node] = MappingProxyType({k: float(v) for k, v in coeffs.items()})
        frozen_vars: dict[str, float] = {}
        for node in nodes:
            variance = self.noise_variances.get(node, 1.0)
            if isinstance(variance, bool) or not isinstance(variance, (int, float)):
                raise ValueError(f"noise variance for {node!r} must be > 0")
            # NaN fails every comparison, so a ``<= 0`` test alone lets it (and
            # +inf) into the algebra: every downstream mean, covariance and PNS
            # bound would then be NaN while the verdict still said "estimated".
            if not math.isfinite(float(variance)) or float(variance) <= 0.0:
                raise ValueError(f"noise variance for {node!r} must be finite and > 0")
            frozen_vars[node] = float(variance)
        object.__setattr__(self, "nodes", nodes)
        object.__setattr__(self, "coefficients", MappingProxyType(frozen_coeffs))
        object.__setattr__(self, "noise_variances", MappingProxyType(frozen_vars))
        object.__setattr__(self, "topological_order", order)


def _normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


class CounterfactualEngine:
    """Pearl 3-step counterfactual inference over a linear-Gaussian SCM."""

    def __init__(self, scm: LinearGaussianSCM, dag: CausalDAG, min_samples: int = 30) -> None:
        if not isinstance(scm, LinearGaussianSCM):
            raise TypeError("scm must be a LinearGaussianSCM")
        if not isinstance(dag, CausalDAG):
            raise TypeError("dag must be a CausalDAG")
        if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples <= 0:
            raise ValueError("min_samples must be a positive int")
        if set(scm.nodes) != set(dag.nodes):
            raise ValueError("SCM nodes must match DAG nodes")
        # The engine decides identification on the DAG but propagates the SCM, so
        # the two graphs must be the *same* graph: an edge present in one and
        # absent from the other would let a back-door check pass on a structure
        # that the arithmetic then ignores (or vice versa).
        for node in scm.nodes:
            scm_parents = set(scm.coefficients.get(node, {}))
            dag_parents = set(dag.parents(node))
            if scm_parents != dag_parents:
                raise ValueError(
                    f"SCM parents for {node!r} do not match the DAG edges: "
                    f"declared {sorted(scm_parents)}, graph {sorted(dag_parents)}"
                )
        self._scm = scm
        self._dag = dag
        self._min_samples = min_samples

    # ------------------------------------------------------------ algebra --

    def _index(self) -> dict[str, int]:
        return {node: i for i, node in enumerate(self._scm.topological_order)}

    def structural_matrix(self) -> np.ndarray:
        """``B`` with ``B[i, j]`` the coefficient of parent ``j`` in node ``i``."""
        index = self._index()
        dim = len(index)
        matrix = np.zeros((dim, dim), dtype=np.float64)
        for node in self._scm.topological_order:
            row = index[node]
            for parent, coefficient in self._scm.coefficients[node].items():
                matrix[row, index[parent]] = float(coefficient)
        return matrix

    def transfer_matrix(self, intervened: frozenset[str] | set[str] | None = None) -> np.ndarray:
        """``M_do``: how exogenous noise reaches every variable after surgery.

        ``do(X_k = x)`` does two things to the transfer matrix, and both matter:

        * the structural equation of ``X_k`` is cut (row ``k`` of ``B`` becomes
          zero), because the intervention replaces it;
        * the disturbance ``eps_k`` stops existing, so column ``k`` is zeroed as
          well.  Keeping it would leave ``eps_k`` flowing into ``X_k``'s
          descendants -- the surgery would leak the very variance it removes.
        """
        matrix = self.structural_matrix()
        index = self._index()
        if intervened:
            for node in sorted(intervened):
                if node not in index:
                    raise ValueError(f"unknown intervention node {node!r}")
                matrix[index[node], :] = 0.0
        identity = np.eye(matrix.shape[0], dtype=np.float64)
        # ``B`` is strictly triangular, so ``I - B`` is unit triangular and this
        # inverse is exact up to floating-point rounding.
        transfer: np.ndarray = np.linalg.inv(identity - matrix)
        if intervened:
            for node in sorted(intervened):
                row = index[node]
                transfer[row, :] = 0.0
                transfer[:, row] = 0.0
        return transfer

    @staticmethod
    def _joseph_update(
        prior_cov: np.ndarray, observation: np.ndarray, noise_cov: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Joseph-form posterior: (I-KH) P (I-KH)^T + K R K^T (PSD-guaranteed)."""
        dim = prior_cov.shape[0]
        identity = np.eye(dim)
        innovation = observation @ prior_cov @ observation.T + noise_cov
        gain = prior_cov @ observation.T @ np.linalg.inv(innovation)
        residual = identity - gain @ observation
        posterior = residual @ prior_cov @ residual.T + gain @ noise_cov @ gain.T
        posterior = 0.5 * (posterior + posterior.T)
        return posterior, gain

    def abduct(
        self,
        evidence: Mapping[str, float],
        n_samples: int,
        adjustment_values: Mapping[str, float] | None = None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Posterior ``(mean, covariance)`` of the exogenous noise vector.

        The observation matrix is built from the *transfer* matrix rows of the
        observed endogenous variables (``H[i] = M[index(i), :]``), because
        observing ``X_i`` observes a linear combination of every upstream
        disturbance.  The finite-sample estimate of that posterior carries
        ``1/sqrt(n)`` error, so the prior is inflated by ``1 + 1/n``.
        """
        if isinstance(n_samples, bool) or not isinstance(n_samples, int) or n_samples <= 0:
            raise ValueError("n_samples must be a positive int")
        index = self._index()
        order = list(self._scm.topological_order)
        dim = len(order)
        variances = np.diag([self._scm.noise_variances[node] for node in order])
        prior_cov = variances * (1.0 + 1.0 / float(n_samples))
        conditioned: dict[str, float] = {
            node: float(value) * 1.0 for node, value in evidence.items()
        }
        for node, value in (adjustment_values or {}).items():
            conditioned[node] = float(value)
        if not conditioned:
            return np.zeros(dim, dtype=np.float64), prior_cov
        observed = sorted(conditioned, key=lambda node: index[node])
        transfer = self.transfer_matrix()
        observation = np.vstack([transfer[index[node], :] for node in observed])
        noise_cov = (
            np.diag([self._scm.noise_variances[node] for node in observed]) * _ABDUCTION_RIDGE
        )
        posterior_cov, gain = self._joseph_update(prior_cov, observation, noise_cov)
        residual = np.array([conditioned[node] for node in observed], dtype=np.float64)
        posterior_mean: np.ndarray = gain @ residual
        return posterior_mean, posterior_cov

    def predict(
        self,
        posterior_mean: np.ndarray,
        posterior_cov: np.ndarray,
        intervention: Mapping[str, float],
    ) -> tuple[np.ndarray, np.ndarray]:
        """Propagate the abducted posterior through the mutilated model."""
        index = self._index()
        order = list(self._scm.topological_order)
        dim = len(order)
        means = np.zeros(dim, dtype=np.float64)
        for node in order:
            row = index[node]
            if node in intervention:
                means[row] = float(intervention[node])
                continue
            value = float(posterior_mean[row])
            for parent, coefficient in self._scm.coefficients[node].items():
                value += float(coefficient) * float(means[index[parent]])
            means[row] = value
        transfer = self.transfer_matrix(set(intervention))
        covariance = transfer @ posterior_cov @ transfer.T
        covariance = 0.5 * (covariance + covariance.T)
        return means, covariance

    # ------------------------------------------------------------ queries --

    def _treatment_is_identifiable(
        self, treatment: str, outcome: str, adjustment_set: set[str] | None
    ) -> tuple[bool, str]:
        if adjustment_set is None:
            mutilated = self._dag.without_outgoing(treatment)
            if not mutilated.is_d_separated(treatment, outcome, set()):
                return False, "back-door path open and no adjustment set provided"
            return True, ""
        if not self._dag.is_valid_backdoor_set(treatment, outcome, set(adjustment_set)):
            return False, "adjustment set does not satisfy the back-door criterion"
        return True, ""

    @staticmethod
    def _require_adjustment_values(
        adjustment_set: set[str] | None,
        adjustment_values: Mapping[str, float] | None,
        intervention: Mapping[str, float],
        outcome: str,
    ) -> None:
        """Refuse adjustment values that the identification step never blessed."""
        if not adjustment_values:
            return
        if adjustment_set is None:
            raise ValueError("adjustment_values require an explicit adjustment_set")
        stray = set(adjustment_values) - set(adjustment_set)
        if stray:
            raise ValueError(
                f"adjustment_values for {sorted(stray)} are outside the adjustment set "
                f"{sorted(adjustment_set)}"
            )
        forbidden = set(adjustment_values) & (set(intervention) | {outcome})
        if forbidden:
            raise ValueError(
                f"adjustment_values may not condition on the treatment or outcome "
                f"{sorted(forbidden)}"
            )
        for node, value in adjustment_values.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"adjustment value for {node!r} must be a number")
            if not math.isfinite(float(value)):
                raise ValueError(f"adjustment value for {node!r} must be finite")

    def infer_counterfactual(
        self,
        evidence: Mapping[str, float],
        intervention: Mapping[str, float],
        outcome: str,
        n_samples: int,
        adjustment_set: set[str] | None = None,
        adjustment_values: Mapping[str, float] | None = None,
        baseline_intervention: Mapping[str, float] | None = None,
        threshold: float = 0.0,
    ) -> CounterfactualResult:
        """Run abduction -> action -> prediction for ``do(intervention)``.

        ``p_active`` is ``P(Y_{do(intervention)} > threshold)`` and
        ``p_baseline`` the same tail probability under ``baseline_intervention``
        (defaulting to ``do(T = 0)`` for a single treatment, else the
        un-intervened regime), giving the exact Tian–Pearl bounds
        ``max(0, p1 - p0)`` and ``min(p1, 1 - p0)``.
        """
        if outcome not in self._scm.nodes:
            raise ValueError(f"unknown outcome {outcome!r}")
        for node in list(evidence) + list(intervention):
            if node not in self._scm.nodes:
                raise ValueError(f"unknown node {node!r}")
        if isinstance(n_samples, bool) or not isinstance(n_samples, int) or n_samples < 0:
            raise ValueError("n_samples must be a non-negative int")
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise ValueError("threshold must be a number")
        if not math.isfinite(float(threshold)):
            raise ValueError("threshold must be finite")
        # Adjustment values are evidence the caller *chooses*: conditioning on a
        # node that is not in the declared back-door set (or on the treatment
        # itself) silently moves the posterior, and with it the PNS bounds.  The
        # values are therefore only accepted for nodes the identification step
        # actually certified.
        self._require_adjustment_values(adjustment_set, adjustment_values, intervention, outcome)
        # Checked per mapping, not on a merged dict: an intervention on the
        # treatment would otherwise hide a NaN *evidence* value for the same node
        # (the merge keeps the intervention's entry) while abduction still used
        # the NaN.
        for label, mapping in (("evidence", evidence), ("intervention", intervention)):
            for node, value in mapping.items():
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"{label} value for node {node!r} must be a number")
                if not math.isfinite(float(value)):
                    raise ValueError(f"{label} value for node {node!r} must be finite")
        if n_samples < self._min_samples:
            return CounterfactualResult(
                verdict=CounterfactualVerdict.ABSTAIN_INSUFFICIENT_EVIDENCE,
                mu_y=0.0,
                sigma2_y=0.0,
                pns_lower=0.0,
                pns_upper=0.0,
                n_samples=n_samples,
                reason=f"n_samples={n_samples} below min_samples={self._min_samples}",
            )
        for treatment in sorted(intervention):
            identifiable, reason = self._treatment_is_identifiable(
                treatment, outcome, adjustment_set
            )
            if not identifiable:
                return CounterfactualResult(
                    verdict=CounterfactualVerdict.UNIDENTIFIABLE,
                    mu_y=0.0,
                    sigma2_y=0.0,
                    pns_lower=0.0,
                    pns_upper=0.0,
                    n_samples=n_samples,
                    reason=f"treatment {treatment!r}: {reason}",
                )
        posterior_mean, posterior_cov = self.abduct(evidence, n_samples, adjustment_values)
        means, covariance = self.predict(posterior_mean, posterior_cov, intervention)
        index = self._index()
        mu_y = float(means[index[outcome]])
        sigma2_y = float(max(covariance[index[outcome], index[outcome]], 0.0))

        if baseline_intervention is None:
            if len(intervention) == 1:
                treatment = next(iter(intervention))
                baseline: Mapping[str, float] = {treatment: 0.0}
            else:
                baseline = {}
        else:
            baseline = dict(baseline_intervention)
        baseline_means, baseline_covariance = self.predict(posterior_mean, posterior_cov, baseline)
        mu_y_baseline = float(baseline_means[index[outcome]])
        sigma2_y_baseline = float(max(baseline_covariance[index[outcome], index[outcome]], 0.0))

        p_active = 1.0 - _normal_cdf(
            (float(threshold) - mu_y) / (math.sqrt(sigma2_y) if sigma2_y > 0.0 else 1e-9)
        )
        p_baseline = 1.0 - _normal_cdf(
            (float(threshold) - mu_y_baseline)
            / (math.sqrt(sigma2_y_baseline) if sigma2_y_baseline > 0.0 else 1e-9)
        )
        pns_lower = max(0.0, p_active - p_baseline)
        pns_upper = min(p_active, 1.0 - p_baseline)
        return CounterfactualResult(
            verdict=CounterfactualVerdict.ESTIMATED,
            mu_y=mu_y,
            sigma2_y=sigma2_y,
            pns_lower=float(pns_lower),
            pns_upper=float(pns_upper),
            n_samples=n_samples,
            reason="estimated via Pearl 3-step SCM inference",
            mu_y_baseline=mu_y_baseline,
            sigma2_y_baseline=sigma2_y_baseline,
            p_active=float(p_active),
            p_baseline=float(p_baseline),
        )
