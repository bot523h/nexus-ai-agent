"""Anytime-valid sequential inference (Wave 5).

Empirical-Bernstein confidence sequences for bounded observations and Ville's
inequality e-processes ``E_t = prod(1 + lam_i (X_i - mu0))`` that reject ``H0``
iff ``E_t >= 1/alpha`` with guaranteed Type-I error
``P_{H0}(exists t: E_t >= 1/alpha) <= alpha`` under optional stopping.

Both objects refuse data outside their declared support instead of silently
producing a number: an observation that cannot lie in the bounded model is a
modelling error, not an outlier.

The e-process has two correctness conditions that a naive implementation gets
wrong:

* the betting fraction ``lam_t`` must be *predictable* -- a function of
  ``X_1 .. X_{t-1}`` only.  :meth:`EProcess.predictable_lambda` derives it from
  the running past statistics, and :meth:`EProcess.update` can take it directly;
* ``lam_t`` must keep every factor positive on the support, i.e. lie in
  ``[-0.99 / (1 - mu0), 0.99 / mu0]`` for ``X_t in [0, 1]``.  Any supplied
  fraction is clipped into that interval, so ``1 + lam_t (x - mu0) > 0`` holds
  even at the endpoints (the remaining ``0.01`` is the margin).
"""

from __future__ import annotations

import math

__all__ = ["EmpiricalBernsteinCS", "EProcess"]

#: Fraction of the Ville interval actually bet: the remaining margin keeps
#: ``1 + lam (x - mu0)`` strictly positive at ``x = 0`` and ``x = 1``.
_VILLE_MARGIN = 0.99


class EmpiricalBernsteinCS:
    """Anytime-valid empirical-Bernstein confidence sequence on ``[0, bound]``."""

    def __init__(self, alpha: float = 0.05, bound: float = 1.0) -> None:
        if (
            isinstance(alpha, bool)
            or not isinstance(alpha, (int, float))
            or not (0.0 < float(alpha) < 1.0)
        ):
            raise ValueError("alpha must be in (0, 1)")
        if isinstance(bound, bool) or not isinstance(bound, (int, float)) or float(bound) <= 0.0:
            raise ValueError("bound must be > 0")
        if not math.isfinite(float(bound)):
            raise ValueError("bound must be finite")
        self._alpha = float(alpha)
        self._bound = float(bound)
        self._n = 0
        self._mean = 0.0
        self._m2 = 0.0

    @property
    def n(self) -> int:
        return self._n

    @property
    def bound(self) -> float:
        return self._bound

    def update(self, x: float) -> tuple[float, float]:
        """Observe ``x`` and return the current ``(lower, upper)`` sequence."""
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(float(x)):
            raise ValueError("x must be finite")
        value = float(x)
        # The bound is part of the model: a sample outside ``[0, bound]`` makes
        # every constant in the Bernstein bound invalid, so it is refused rather
        # than clipped.
        if value < 0.0 or value > self._bound:
            raise ValueError(f"x must be in [0, {self._bound}]")
        self._n += 1
        delta = value - self._mean
        self._mean += delta / self._n
        self._m2 += delta * (value - self._mean)
        variance = self._m2 / self._n if self._n > 0 else 0.0
        log_term = math.log(3.0 * self._n * self._n / self._alpha)
        radius = (
            math.sqrt(2.0 * variance * log_term / self._n) + 3.0 * self._bound * log_term / self._n
        )
        return (max(0.0, self._mean - radius), min(self._bound, self._mean + radius))


class EProcess:
    """Ville e-process for testing ``H0: mean == mu0`` on ``[0, 1]`` data."""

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
        self._sum = 0.0
        self._sum_squares = 0.0

    @property
    def e_value(self) -> float:
        return self._e_value

    @property
    def threshold(self) -> float:
        return 1.0 / self._alpha

    @property
    def is_rejected(self) -> bool:
        return self._e_value >= self.threshold

    @property
    def observations(self) -> int:
        return self._t

    @property
    def lambda_bounds(self) -> tuple[float, float]:
        """The Ville interval ``[-0.99/(1-mu0), 0.99/mu0]``."""
        return (
            -_VILLE_MARGIN / (1.0 - self._mu0),
            _VILLE_MARGIN / self._mu0,
        )

    def clip_lambda(self, lam: float) -> float:
        """Clip a betting fraction into the interval that keeps factors positive."""
        if isinstance(lam, bool) or not isinstance(lam, (int, float)):
            raise ValueError("lam must be a number")
        if not math.isfinite(float(lam)):
            raise ValueError("lam must be finite")
        low, high = self.lambda_bounds
        return min(max(float(lam), low), high)

    def predictable_lambda(self) -> float:
        """``lam_t`` computed strictly from ``X_1 .. X_{t-1}``.

        A fraction that saw ``X_t`` would make the e-process inadmissible (the
        Type-I guarantee comes from predictability), so this is the only
        automatic choice: a plug-in fraction on the running mean and variance of
        the *past* observations, clipped into the Ville interval.
        """
        if self._t == 0:
            return self.clip_lambda(0.5)
        mean = self._sum / self._t
        variance = max(self._sum_squares / self._t - mean * mean, 0.0)
        gap = mean - self._mu0
        raw = gap / max(variance + gap * gap, 0.25)
        return self.clip_lambda(raw)

    def update(self, x: float) -> float:
        """Multiply in one factor ``1 + lam_t (x - mu0)`` and return ``E_t``.

        ``lam_t`` is always :meth:`predictable_lambda` -- computed from the
        *past* observations, before ``x`` is folded in.  No caller-supplied
        fraction is accepted: the class cannot verify that an externally
        computed fraction never saw ``X_t``, and a fraction that did voids the
        Type-I guarantee the whole object exists to provide.  A betting strategy
        belongs in a subclass overriding :meth:`predictable_lambda`, which is
        also called before the current sample is recorded.
        """
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(float(x)):
            raise ValueError("x must be finite")
        value = float(x)
        if value < 0.0 or value > 1.0:
            raise ValueError("x must be in [0, 1]")
        fraction = self.predictable_lambda()
        factor = 1.0 + fraction * (value - self._mu0)
        # Clipping guarantees this; keeping the assertion documents the invariant
        # that makes the Ville argument valid.
        if factor <= 0.0:  # pragma: no cover - unreachable after clipping
            raise ValueError("lambda must keep 1 + lam*(x - mu0) > 0")
        self._e_value *= factor
        self._t += 1
        self._sum += value
        self._sum_squares += value * value
        return self._e_value
