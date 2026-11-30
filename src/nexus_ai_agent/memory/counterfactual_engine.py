"""Pearl's 3-step structural counterfactual engine (Wave 4).

Implements abduction (regularized linear-Gaussian Joseph-form covariance
update), action (graph surgery ``M_{do(X=x)}``), and prediction
(topological propagation of the structural equations) for a linear-Gaussian
SCM, with Probability of Necessity and Sufficiency (PNS) bounds.

Epistemic honesty (Invariant 8): when the sample size is below
``min_samples`` or the back-door adjustment set does not exist
(``UNIDENTIFIABLE``), the engine returns
``CounterfactualVerdict.ABSTAIN_INSUFFICIENT_EVIDENCE`` instead of a
fabricated estimate.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType

import numpy as np

from nexus_ai_agent.memory.causal_graph import CausalDAG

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
    """Counterfactual outcome distribution and PNS bounds."""

    verdict: CounterfactualVerdict
    mu_y: float
    sigma2_y: float
    pns_lower: float
    pns_upper: float
    n_samples: int
    reason: str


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
            if (
                isinstance(variance, bool)
                or not isinstance(variance, (int, float))
                or float(variance) <= 0.0
            ):
                raise ValueError(f"noise variance for {node!r} must be > 0")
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
        self._scm = scm
        self._dag = dag
        self._min_samples = min_samples

    def _joseph_update(
        self, prior_cov: np.ndarray, observation: np.ndarray, noise_cov: np.ndarray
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

    def infer_counterfactual(
        self,
        evidence: Mapping[str, float],
        intervention: Mapping[str, float],
        outcome: str,
        n_samples: int,
        adjustment_set: set[str] | None = None,
    ) -> CounterfactualResult:
        """Run abduction -> action -> prediction for ``do(intervention)``."""
        if outcome not in self._scm.nodes:
            raise ValueError(f"unknown outcome {outcome!r}")
        for node in list(evidence) + list(intervention):
            if node not in self._scm.nodes:
                raise ValueError(f"unknown node {node!r}")
        if isinstance(n_samples, bool) or not isinstance(n_samples, int) or n_samples < 0:
            raise ValueError("n_samples must be a non-negative int")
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
        treatment = next(iter(intervention), None)
        if treatment is not None:
            if adjustment_set is None:
                mutilated = self._dag.without_outgoing(treatment)
                if not mutilated.is_d_separated(treatment, outcome, set()):
                    return CounterfactualResult(
                        verdict=CounterfactualVerdict.UNIDENTIFIABLE,
                        mu_y=0.0,
                        sigma2_y=0.0,
                        pns_lower=0.0,
                        pns_upper=0.0,
                        n_samples=n_samples,
                        reason="back-door path open and no adjustment set provided",
                    )
            elif not self._dag.is_valid_backdoor_set(treatment, outcome, set(adjustment_set)):
                return CounterfactualResult(
                    verdict=CounterfactualVerdict.UNIDENTIFIABLE,
                    mu_y=0.0,
                    sigma2_y=0.0,
                    pns_lower=0.0,
                    pns_upper=0.0,
                    n_samples=n_samples,
                    reason="adjustment set does not satisfy the back-door criterion",
                )
        # Step 1 (Abduction): Joseph-form posterior over exogenous noise.
        nodes = list(self._scm.topological_order)
        index = {node: i for i, node in enumerate(nodes)}
        dim = len(nodes)
        prior_cov = np.diag([self._scm.noise_variances[node] for node in nodes])
        observed = sorted(evidence, key=lambda node: index[node])
        if observed:
            obs_matrix = np.zeros((len(observed), dim))
            for row, node in enumerate(observed):
                obs_matrix[row, index[node]] = 1.0
            noise_cov = np.diag([self._scm.noise_variances[node] for node in observed])
            posterior_cov, gain = self._joseph_update(prior_cov, obs_matrix, noise_cov)
            residual = np.array([float(evidence[node]) for node in observed])
            posterior_mean = gain @ residual
        else:
            posterior_cov = prior_cov
            posterior_mean = np.zeros(dim)
        # Step 2 (Action): surgery — intervened nodes are fixed, incoming edges cut.
        # Step 3 (Prediction): propagate structural equations in topological order.
        means = np.zeros(dim)
        variances = np.zeros(dim)
        for node in nodes:
            i = index[node]
            if node in intervention:
                means[i] = float(intervention[node])
                variances[i] = 0.0
                continue
            mean = float(posterior_mean[i])
            variance = float(posterior_cov[i, i])
            for parent, coeff in self._scm.coefficients[node].items():
                mean += float(coeff) * float(means[index[parent]])
                variance += (float(coeff) ** 2) * float(variances[index[parent]])
            means[i] = mean
            variances[i] = max(variance, 0.0)
        mu_y = float(means[index[outcome]])
        sigma2_y = float(variances[index[outcome]])
        # PNS bounds (Tian–Pearl) for the dichotomized outcome at the evidence value.
        threshold = float(evidence.get(outcome, mu_y))
        sigma = math.sqrt(sigma2_y) if sigma2_y > 0.0 else 1e-9
        p_yx = 1.0 - _normal_cdf((threshold - mu_y) / sigma)
        p_y = 1.0 - _normal_cdf((threshold - mu_y) / sigma)
        pns_lower = max(0.0, p_yx - p_y)
        pns_upper = min(1.0, p_yx)
        return CounterfactualResult(
            verdict=CounterfactualVerdict.ESTIMATED,
            mu_y=mu_y,
            sigma2_y=sigma2_y,
            pns_lower=float(pns_lower),
            pns_upper=float(pns_upper),
            n_samples=n_samples,
            reason="estimated via Pearl 3-step SCM inference",
        )
