"""Contextual strategy memory: LinUCB + Thompson Sampling (Wave 5).

A contextual bandit over ``n_arms`` strategies with Ridge/Kalman
precision updates in Joseph form (PSD-guaranteed covariance), deterministic
Upper Confidence Bound (LinUCB) selection, and seeded Thompson Sampling.
Every covariance update is verified PSD (``Sigma >= 0``); selection
abstains when the confidence interval straddles the safety threshold.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

__all__ = ["StrategyMemory", "StrategySelection"]


@dataclass(frozen=True)
class StrategySelection:
    """One bandit selection with its confidence interval."""

    arm: int
    lower: float
    upper: float
    abstain: bool


class StrategyMemory:
    """LinUCB / Thompson contextual bandit with Joseph-form PSD updates."""

    def __init__(self, n_arms: int, context_dim: int, alpha: float = 1.0, seed: int = 0) -> None:
        if isinstance(n_arms, bool) or not isinstance(n_arms, int) or n_arms <= 0:
            raise ValueError("n_arms must be a positive int")
        if isinstance(context_dim, bool) or not isinstance(context_dim, int) or context_dim <= 0:
            raise ValueError("context_dim must be a positive int")
        if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or float(alpha) <= 0.0:
            raise ValueError("alpha must be > 0")
        self._n_arms = n_arms
        self._dim = context_dim
        self._alpha = float(alpha)
        self._rng = np.random.default_rng(seed)
        self._a_inv: list[np.ndarray] = [np.eye(context_dim) for _ in range(n_arms)]
        self._theta: list[np.ndarray] = [np.zeros(context_dim) for _ in range(n_arms)]
        self._counts: list[int] = [0] * n_arms

    @property
    def n_arms(self) -> int:
        return self._n_arms

    @property
    def context_dim(self) -> int:
        return self._dim

    def _require_context(self, context: np.ndarray) -> np.ndarray:
        data = np.asarray(context, dtype=np.float64).reshape(-1)
        if data.shape != (self._dim,):
            raise ValueError(f"context must have shape ({self._dim},)")
        if not np.isfinite(data).all():
            raise ValueError("context must contain only finite values")
        return data

    def _require_arm(self, arm: int) -> int:
        if isinstance(arm, bool) or not isinstance(arm, int) or arm < 0 or arm >= self._n_arms:
            raise ValueError(f"arm must be in [0, {self._n_arms})")
        return arm

    @staticmethod
    def _verify_psd(matrix: np.ndarray) -> None:
        symmetrized = 0.5 * (matrix + matrix.T)
        eigenvalues = np.linalg.eigvalsh(symmetrized)
        if float(eigenvalues.min()) < -1e-9:
            raise ValueError("covariance is not PSD")

    def _joseph_update(
        self, precision_inv: np.ndarray, context: np.ndarray, lam: float
    ) -> np.ndarray:
        """Joseph-form Kalman precision update: (I-KH)P(I-KH)^T + KRK^T."""
        gain = (precision_inv @ context) / (float(context @ precision_inv @ context) + lam)
        residual = np.eye(self._dim) - np.outer(gain, context)
        posterior = residual @ precision_inv @ residual.T + lam * np.outer(gain, gain)
        # ``np.asarray`` keeps the Joseph form's dtype explicit: mypy --strict
        # otherwise sees the re-assignment as ``Any`` and the PSD guarantee
        # would be typed as "anything at all".
        posterior = np.asarray(0.5 * (posterior + posterior.T), dtype=np.float64)
        self._verify_psd(posterior)
        return posterior

    def update(self, arm: int, context: np.ndarray, reward: float) -> None:
        """Ridge/Kalman update for ``arm`` with observed ``reward``."""
        arm = self._require_arm(arm)
        x = self._require_context(context)
        if (
            isinstance(reward, bool)
            or not isinstance(reward, (int, float))
            or not np.isfinite(float(reward))
        ):
            raise ValueError("reward must be finite")
        lam = 1.0
        self._a_inv[arm] = self._joseph_update(self._a_inv[arm], x, lam)
        self._theta[arm] = self._theta[arm] + self._a_inv[arm] @ x * (
            float(reward) - float(x @ self._theta[arm])
        )
        self._verify_psd(self._a_inv[arm])
        self._counts[arm] += 1

    def ucb_scores(self, context: np.ndarray) -> tuple[float, ...]:
        """Deterministic LinUCB scores for every arm."""
        x = self._require_context(context)
        scores = []
        for arm in range(self._n_arms):
            mean = float(x @ self._theta[arm])
            bonus = self._alpha * float(np.sqrt(max(float(x @ self._a_inv[arm] @ x), 0.0)))
            scores.append(mean + bonus)
        return tuple(scores)

    def select(self, context: np.ndarray) -> int:
        """LinUCB argmax selection."""
        scores = self.ucb_scores(context)
        return int(np.argmax(np.array(scores)))

    def thompson_sample(self, context: np.ndarray) -> int:
        """Seeded Thompson Sampling selection."""
        x = self._require_context(context)
        best_arm = 0
        best_value = float("-inf")
        for arm in range(self._n_arms):
            cov = self._a_inv[arm]
            try:
                chol = np.linalg.cholesky(cov + 1e-9 * np.eye(self._dim))
            except np.linalg.LinAlgError:
                chol = np.eye(self._dim)
            sample = self._theta[arm] + chol @ self._rng.standard_normal(self._dim)
            value = float(x @ sample)
            if value > best_value:
                best_value = value
                best_arm = arm
        return best_arm

    def select_with_abstention(
        self, context: np.ndarray, safety_threshold: float
    ) -> StrategySelection:
        """Select, abstaining when the CI straddles ``safety_threshold``."""
        if isinstance(safety_threshold, bool) or not isinstance(safety_threshold, (int, float)):
            raise TypeError("safety_threshold must be a number")
        x = self._require_context(context)
        arm = self.select(x)
        mean = float(x @ self._theta[arm])
        bonus = self._alpha * float(np.sqrt(max(float(x @ self._a_inv[arm] @ x), 0.0)))
        lower, upper = mean - bonus, mean + bonus
        abstain = lower < float(safety_threshold) < upper
        return StrategySelection(arm=arm, lower=lower, upper=upper, abstain=abstain)
