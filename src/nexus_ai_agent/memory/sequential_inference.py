"""Anytime-valid sequential inference (Wave 5).

Empirical-Bernstein confidence sequences for bounded observations and
Ville's-inequality e-processes ``E_t = prod(1 + lam_i (X_i - mu0))`` that
reject ``H0`` iff ``E_t >= 1/alpha`` with guaranteed Type-I error
``P_{H0}(exists t: E_t >= 1/alpha) <= alpha`` under optional stopping.
"""

from __future__ import annotations

import math

__all__ = ["EmpiricalBernsteinCS", "EProcess"]


class EmpiricalBernsteinCS:
    """Anytime-valid empirical-Bernstein confidence sequence on [0, 1]."""

    def __init__(self, alpha: float = 0.05, bound: float = 1.0) -> None:
        if (
            isinstance(alpha, bool)
            or not isinstance(alpha, (int, float))
            or not (0.0 < float(alpha) < 1.0)
        ):
            raise ValueError("alpha must be in (0, 1)")
        if isinstance(bound, bool) or not isinstance(bound, (int, float)) or float(bound) <= 0.0:
            raise ValueError("bound must be > 0")
        self._alpha = float(alpha)
        self._bound = float(bound)
        self._n = 0
        self._mean = 0.0
        self._m2 = 0.0

    @property
    def n(self) -> int:
        return self._n

    def update(self, x: float) -> tuple[float, float]:
        """Observe ``x`` and return the current ``(lower, upper)`` sequence."""
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(float(x)):
            raise ValueError("x must be finite")
        value = float(x)
        if value < 0.0 or value > 1.0:
            raise ValueError("x must be in [0, 1]")
        self._n += 1
        delta = value - self._mean
        self._mean += delta / self._n
        self._m2 += delta * (value - self._mean)
        variance = self._m2 / self._n if self._n > 0 else 0.0
        log_term = math.log(3.0 * self._n * self._n / self._alpha)
        radius = (
            math.sqrt(2.0 * variance * log_term / self._n) + 3.0 * self._bound * log_term / self._n
        )
        return (max(0.0, self._mean - radius), min(1.0, self._mean + radius))


class EProcess:
    """Ville e-process for testing ``H0: mean == mu0`` on [0, 1] data."""

    def __init__(self, mu0: float, alpha: float = 0.05) -> None:
        if (
            isinstance(mu0, bool)
            or not isinstance(mu0, (int, float))
            or not (0.0 < float(mu0) < 1.0)
        ):
            raise ValueError("mu0 must be in (0, 1)")
        if (
            isinstance(alpha, bool)
            or not isinstance(alpha, (int, float))
            or not (0.0 < float(alpha) < 1.0)
        ):
            raise ValueError("alpha must be in (0, 1)")
        self._mu0 = float(mu0)
        self._alpha = float(alpha)
        self._e_value = 1.0
        self._t = 0

    @property
    def e_value(self) -> float:
        return self._e_value

    @property
    def threshold(self) -> float:
        return 1.0 / self._alpha

    @property
    def is_rejected(self) -> bool:
        return self._e_value >= self.threshold

    def update(self, x: float, lam: float) -> float:
        """Multiply in one factor ``1 + lam (x - mu0)`` and return ``E_t``."""
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(float(x)):
            raise ValueError("x must be finite")
        if (
            isinstance(lam, bool)
            or not isinstance(lam, (int, float))
            or not math.isfinite(float(lam))
        ):
            raise ValueError("lam must be finite")
        value, lam_f = float(x), float(lam)
        if value < 0.0 or value > 1.0:
            raise ValueError("x must be in [0, 1]")
        factor = 1.0 + lam_f * (value - self._mu0)
        if factor <= 0.0:
            raise ValueError("lambda must keep 1 + lam*(x - mu0) > 0")
        self._e_value *= factor
        self._t += 1
        return self._e_value
