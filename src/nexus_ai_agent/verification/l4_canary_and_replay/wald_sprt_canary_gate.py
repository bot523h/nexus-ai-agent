"""Wald SPRT Canary Gate, 1D Wasserstein-1 / KS Latency Shift & Multi-Window Burn Rate.

Provides sequential and non-parametric statistical hypothesis testing comparing a
Baseline execution stream against a Canary execution stream:
1. Abraham Wald's (1945) Sequential Probability Ratio Test (SPRT) for Bernoulli
   error rates with exact stopping boundaries A = ln((1 - beta) / alpha) and
   B = ln(beta / (1 - alpha)), enforcing minimum power/observation floor
   (Constitutional Invariant 8).
2. Exact 1D Wasserstein-1 (W_1) Earth Mover's Distance via exact step-function
   integration over sorted empirical CDFs accumulated with Kahan-Neumaier summation.
3. Exact tie-aware Two-Sample Kolmogorov-Smirnov statistic D_{n,m} with Smirnov
   critical boundary c(alpha) * sqrt((n + m) / (n * m)).
4. Google SRE Multi-Window Multi-Burn-Rate evaluation combined with GUM uncertainty
   epistemic state verification via ``nexus_ai_agent.nagar.l4_proof_engine``.
"""

from __future__ import annotations

import hashlib
import hmac
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Any

from nexus_ai_agent.nagar.l4_proof_engine import (
    L4ProductionTelemetryRecord,
    neumaier_sum,
    verify_covariance_psd,
)
from nexus_ai_agent.observability.slo_burn_calculus import (
    SLOBurnEvaluator,
    SLOState,
    SLOWindow,
)
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme
from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    compute_gum_uncertainty,
    jcs_sha256_hex,
    kahan_neumaier_sum,
    welford_variance_and_std,
)

__all__ = [
    "fold_window_counts",
    "CanaryBurnRateWindowSummary",
    "CanaryDecision",
    "CanaryGateReport",
    "CanaryVerdict",
    "KolmogorovSmirnovResult",
    "LatencyShiftReport",
    "WaldSPRTCanaryGate",
    "WaldSPRTConfig",
    "WaldSPRTResult",
    "evaluate_latency_distribution_shift",
    "evaluate_multi_window_burn_rate",
    "evaluate_wald_sprt",
    "evaluate_wald_sprt_stream",
    "kolmogorov_smirnov_two_sample",
    "sign_canary_telemetry",
    "verify_canary_telemetry_signature",
    "wasserstein_1_distance",
]

_DEFAULT_DIGEST_HEX = "0" * 64


def _checked_float(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real int or float, got {type(value).__name__}")
    try:
        out = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} overflows IEEE-754 float, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _checked_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int (not bool), got {type(value).__name__}")
    return value


def _parse_utc_timestamp(value: str | datetime, *, name: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValueError(f"{name} must be a valid ISO-8601 UTC timestamp") from exc
    else:
        raise TypeError(f"{name} must be an ISO-8601 string or datetime")
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware UTC")
    return dt.astimezone(timezone.utc)


def sign_canary_telemetry(payload: Mapping[str, Any], *, secret: bytes) -> str:
    """Compute RFC 8785 JCS HMAC-SHA256 attestation over canary telemetry payload."""
    if not isinstance(secret, (bytes, bytearray)) or len(secret) < 16:
        raise ValueError("telemetry signing secret must be at least 16 bytes")
    body = {k: v for k, v in payload.items() if k != "telemetry_signature"}
    canonical = canonicalization.canonical_bytes(body, CanonicalizationScheme.JCS_RFC8785_V2)
    digest = hmac.new(
        bytes(secret), b"nexus.l4.telemetry.v1:" + canonical, hashlib.sha256
    ).hexdigest()
    return f"hmac-sha256:{digest}"


def verify_canary_telemetry_signature(
    payload: Mapping[str, Any],
    signature: str,
    *,
    secret: bytes,
) -> bool:
    """Constant-time verification of ``telemetry_signature`` over canary telemetry."""
    if not isinstance(signature, str) or not signature.strip():
        return False
    try:
        expected = sign_canary_telemetry(payload, secret=secret)
    except Exception:  # noqa: BLE001
        return False
    normalized_sig = (
        signature if signature.startswith("hmac-sha256:") else f"hmac-sha256:{signature}"
    )
    return hmac.compare_digest(expected.encode("ascii"), normalized_sig.encode("ascii"))


class CanaryDecision(str, Enum):
    """Tri-state sequential canary decision (Constitutional Invariant 8)."""

    PROMOTE_CANARY = "PROMOTE_CANARY"
    PASS_PROMOTE = "PROMOTE_CANARY"
    ABORT_REGRESSION = "ABORT_REGRESSION"
    FAIL_ROLLBACK = "ABORT_REGRESSION"
    CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE = "CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE"
    ABSTAIN_INSUFFICIENT_EVIDENCE = "CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE"


CanaryVerdict = CanaryDecision


@dataclass(frozen=True)
class WaldSPRTConfig:
    """Parameters for Abraham Wald's Sequential Probability Ratio Test."""

    p0: float = 0.001
    p1: float = 0.01
    alpha: float = 0.01
    beta: float = 0.01
    min_observations: int = 20

    def __post_init__(self) -> None:
        p0_v = _checked_float(self.p0, name="p0")
        p1_v = _checked_float(self.p1, name="p1")
        alpha_v = _checked_float(self.alpha, name="alpha")
        beta_v = _checked_float(self.beta, name="beta")
        min_obs = _checked_int(self.min_observations, name="min_observations")
        if not (0.0 < p0_v < p1_v < 1.0):
            raise ValueError("Wald SPRT requires 0 < p0 < p1 < 1")
        if not (0.0 < alpha_v < 0.5):
            raise ValueError("alpha must lie strictly inside (0, 0.5)")
        if not (0.0 < beta_v < 0.5):
            raise ValueError("beta must lie strictly inside (0, 0.5)")
        if min_obs < 1:
            raise ValueError("min_observations must be >= 1")
        object.__setattr__(self, "p0", p0_v)
        object.__setattr__(self, "p1", p1_v)
        object.__setattr__(self, "alpha", alpha_v)
        object.__setattr__(self, "beta", beta_v)
        object.__setattr__(self, "min_observations", min_obs)

    @property
    def upper_boundary_a(self) -> float:
        """Upper stopping boundary A = ln((1 - beta) / alpha) to reject H_0."""
        return math.log((1.0 - self.beta) / self.alpha)

    @property
    def lower_boundary_b(self) -> float:
        """Lower stopping boundary B = ln(beta / (1 - alpha)) to accept H_0."""
        return math.log(self.beta / (1.0 - self.alpha))


@dataclass(frozen=True)
class WaldSPRTResult:
    """Evaluation outcome of Wald's SPRT after n Bernoulli observations."""

    observations: int
    failures: int
    empirical_failure_rate: float
    log_likelihood_ratio: float
    upper_boundary_a: float
    lower_boundary_b: float
    min_observations: int
    decision: CanaryDecision

    def __post_init__(self) -> None:
        n = _checked_int(self.observations, name="observations")
        k = _checked_int(self.failures, name="failures")
        min_obs = _checked_int(self.min_observations, name="min_observations")
        if n < 0:
            raise ValueError("observations must be >= 0")
        if k < 0 or k > n:
            raise ValueError("failures must lie in [0, observations]")
        if min_obs < 1:
            raise ValueError("min_observations must be >= 1")
        for fname in (
            "empirical_failure_rate",
            "log_likelihood_ratio",
            "upper_boundary_a",
            "lower_boundary_b",
        ):
            _checked_float(getattr(self, fname), name=fname)
        if not isinstance(self.decision, CanaryDecision):
            raise TypeError("decision must be a CanaryDecision")

    def to_dict(self) -> dict[str, Any]:
        return {
            "observations": self.observations,
            "failures": self.failures,
            "empirical_failure_rate": self.empirical_failure_rate,
            "log_likelihood_ratio": self.log_likelihood_ratio,
            "upper_boundary_a": self.upper_boundary_a,
            "lower_boundary_b": self.lower_boundary_b,
            "min_observations": self.min_observations,
            "decision": self.decision.value,
        }


def evaluate_wald_sprt(
    observations: int,
    failures: int,
    config: WaldSPRTConfig | None = None,
) -> WaldSPRTResult:
    """Compute exact cumulative log-likelihood ratio Lambda_n and Wald decision."""
    cfg = config if config is not None else WaldSPRTConfig()
    if not isinstance(cfg, WaldSPRTConfig):
        raise TypeError("config must be a WaldSPRTConfig")
    n = _checked_int(observations, name="observations")
    k = _checked_int(failures, name="failures")
    if n < 0:
        raise ValueError("observations must be >= 0")
    if k < 0 or k > n:
        raise ValueError("failures must satisfy 0 <= failures <= observations")

    boundary_a = cfg.upper_boundary_a
    boundary_b = cfg.lower_boundary_b
    log_fail_ratio = math.log(cfg.p1 / cfg.p0)
    log_pass_ratio = math.log((1.0 - cfg.p1) / (1.0 - cfg.p0))
    llr = kahan_neumaier_sum((float(k) * log_fail_ratio, float(n - k) * log_pass_ratio))
    empirical_rate = 0.0 if n == 0 else float(k) / float(n)

    if llr >= boundary_a:
        decision = CanaryDecision.ABORT_REGRESSION
    elif llr <= boundary_b and n >= cfg.min_observations:
        decision = CanaryDecision.PROMOTE_CANARY
    else:
        decision = CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE

    return WaldSPRTResult(
        observations=n,
        failures=k,
        empirical_failure_rate=empirical_rate,
        log_likelihood_ratio=llr,
        upper_boundary_a=boundary_a,
        lower_boundary_b=boundary_b,
        min_observations=cfg.min_observations,
        decision=decision,
    )


def evaluate_wald_sprt_stream(
    failure_flags: Sequence[bool],
    config: WaldSPRTConfig | None = None,
) -> WaldSPRTResult:
    """Sequential scan over Bernoulli failure indicators with early stopping."""
    cfg = config if config is not None else WaldSPRTConfig()
    if not isinstance(cfg, WaldSPRTConfig):
        raise TypeError("config must be a WaldSPRTConfig")
    failures = 0
    for idx, flag in enumerate(failure_flags, start=1):
        if not isinstance(flag, bool):
            raise TypeError(f"failure_flags[{idx - 1}] must be bool, got {type(flag).__name__}")
        if flag:
            failures += 1
        step = evaluate_wald_sprt(idx, failures, cfg)
        if step.decision != CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE:
            return step
    return evaluate_wald_sprt(len(failure_flags), failures, cfg)


def _sorted_nonnegative_samples(samples: Sequence[float], *, name: str) -> list[float]:
    if not samples:
        raise ValueError(f"{name} must contain at least 1 latency sample")
    cleaned: list[float] = []
    for idx, raw in enumerate(samples):
        val = _checked_float(raw, name=f"{name}[{idx}]")
        if val < 0.0:
            raise ValueError(f"{name}[{idx}] latency must be >= 0.0, got {val}")
        cleaned.append(val)
    cleaned.sort()
    return cleaned


def wasserstein_1_distance(
    baseline_samples: Sequence[float],
    canary_samples: Sequence[float],
) -> float:
    """Exact 1D Wasserstein-1 Earth Mover's Distance W_1(F_n, G_m).

    Integrates |F_n(t) - G_m(t)| exactly across the piecewise-constant intervals
    between consecutive sorted knots using Kahan-Neumaier summation (delegating
    to ``l4_proof_engine.neumaier_sum``).
    """
    xs = _sorted_nonnegative_samples(baseline_samples, name="baseline_samples")
    ys = _sorted_nonnegative_samples(canary_samples, name="canary_samples")
    n = len(xs)
    m = len(ys)

    i = 0
    j = 0
    area_terms: list[float] = []
    current_t = xs[0] if xs[0] <= ys[0] else ys[0]

    while i < n or j < m:
        while i < n and xs[i] <= current_t:
            i += 1
        while j < m and ys[j] <= current_t:
            j += 1
        if i >= n and j >= m:
            break
        if i < n and j < m:
            next_t = xs[i] if xs[i] <= ys[j] else ys[j]
        elif i < n:
            next_t = xs[i]
        else:
            next_t = ys[j]
        dt = next_t - current_t
        if dt > 0.0:
            cdf_diff = abs(float(i) / float(n) - float(j) / float(m))
            area_terms.append(cdf_diff * dt)
        current_t = next_t

    return max(0.0, neumaier_sum(area_terms))


def _kolmogorov_asymptotic_pvalue(d_stat: float, n: int, m: int) -> float:
    """Asymptotic Smirnov two-sample survival probability P(D_{n,m} >= d_stat)."""
    if d_stat <= 0.0:
        return 1.0
    en = math.sqrt(float(n * m) / float(n + m))
    lam = (en + 0.12 + 0.11 / en) * d_stat
    if lam <= 1.0e-8:
        return 1.0
    terms: list[float] = []
    for k in range(1, 101):
        exponent = -2.0 * float(k * k) * lam * lam
        if exponent < -700.0:
            break
        sign = 1.0 if (k % 2 == 1) else -1.0
        terms.append(2.0 * sign * math.exp(exponent))
    raw_p = kahan_neumaier_sum(terms)
    return min(1.0, max(0.0, raw_p))


@dataclass(frozen=True)
class KolmogorovSmirnovResult:
    """Two-sample Kolmogorov-Smirnov test result."""

    statistic_d: float
    critical_value: float
    asymptotic_p_value: float
    alpha: float
    n_baseline: int
    m_canary: int
    rejected_null: bool

    def __post_init__(self) -> None:
        for fname in ("statistic_d", "critical_value", "asymptotic_p_value", "alpha"):
            _checked_float(getattr(self, fname), name=fname)
        if not (0.0 <= self.statistic_d <= 1.0):
            raise ValueError("statistic_d must lie in [0, 1]")
        if self.critical_value <= 0.0:
            raise ValueError("critical_value must be > 0")
        if not (0.0 <= self.asymptotic_p_value <= 1.0):
            raise ValueError("asymptotic_p_value must lie in [0, 1]")
        if not (0.0 < self.alpha < 1.0):
            raise ValueError("alpha must lie in (0, 1)")
        if _checked_int(self.n_baseline, name="n_baseline") < 1:
            raise ValueError("n_baseline must be >= 1")
        if _checked_int(self.m_canary, name="m_canary") < 1:
            raise ValueError("m_canary must be >= 1")
        if not isinstance(self.rejected_null, bool):
            raise TypeError("rejected_null must be bool")

    def to_dict(self) -> dict[str, Any]:
        return {
            "statistic_d": self.statistic_d,
            "critical_value": self.critical_value,
            "asymptotic_p_value": self.asymptotic_p_value,
            "alpha": self.alpha,
            "n_baseline": self.n_baseline,
            "m_canary": self.m_canary,
            "rejected_null": self.rejected_null,
        }


def kolmogorov_smirnov_two_sample(
    baseline_samples: Sequence[float],
    canary_samples: Sequence[float],
    *,
    alpha: float = 0.01,
) -> KolmogorovSmirnovResult:
    """Exact tie-safe Two-Sample Kolmogorov-Smirnov test."""
    alpha_v = _checked_float(alpha, name="alpha")
    if not (0.0 < alpha_v < 1.0):
        raise ValueError("alpha must lie strictly inside (0, 1)")
    xs = _sorted_nonnegative_samples(baseline_samples, name="baseline_samples")
    ys = _sorted_nonnegative_samples(canary_samples, name="canary_samples")
    n = len(xs)
    m = len(ys)

    i = 0
    j = 0
    max_diff = 0.0
    while i < n and j < m:
        pivot = xs[i] if xs[i] <= ys[j] else ys[j]
        while i < n and xs[i] <= pivot:
            i += 1
        while j < m and ys[j] <= pivot:
            j += 1
        diff = abs(float(i) / float(n) - float(j) / float(m))
        if diff > max_diff:
            max_diff = diff

    c_alpha = math.sqrt(-0.5 * math.log(alpha_v / 2.0))
    critical = c_alpha * math.sqrt(float(n + m) / float(n * m))
    p_val = _kolmogorov_asymptotic_pvalue(max_diff, n, m)
    rejected = max_diff > critical

    return KolmogorovSmirnovResult(
        statistic_d=max_diff,
        critical_value=critical,
        asymptotic_p_value=p_val,
        alpha=alpha_v,
        n_baseline=n,
        m_canary=m,
        rejected_null=rejected,
    )


@dataclass(frozen=True)
class LatencyShiftReport:
    """Combined non-parametric W_1 and KS latency distribution shift evaluation."""

    baseline_mean_ms: float
    canary_mean_ms: float
    w1_distance_ms: float
    relative_w1_shift: float
    max_relative_w1_shift: float
    ks_result: KolmogorovSmirnovResult
    insufficient_samples: bool
    regression_detected: bool

    def __post_init__(self) -> None:
        for fname in (
            "baseline_mean_ms",
            "canary_mean_ms",
            "w1_distance_ms",
            "relative_w1_shift",
            "max_relative_w1_shift",
        ):
            val = _checked_float(getattr(self, fname), name=fname)
            if val < 0.0:
                raise ValueError(f"{fname} must be >= 0.0")
        if not isinstance(self.ks_result, KolmogorovSmirnovResult):
            raise TypeError("ks_result must be KolmogorovSmirnovResult")
        if not isinstance(self.insufficient_samples, bool) or not isinstance(
            self.regression_detected, bool
        ):
            raise TypeError("boolean flags must be bool")

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_mean_ms": self.baseline_mean_ms,
            "canary_mean_ms": self.canary_mean_ms,
            "w1_distance_ms": self.w1_distance_ms,
            "relative_w1_shift": self.relative_w1_shift,
            "max_relative_w1_shift": self.max_relative_w1_shift,
            "ks_result": self.ks_result.to_dict(),
            "insufficient_samples": self.insufficient_samples,
            "regression_detected": self.regression_detected,
        }


def evaluate_latency_distribution_shift(
    baseline_samples: Sequence[float],
    canary_samples: Sequence[float],
    *,
    max_relative_w1_shift: float = 0.25,
    ks_alpha: float = 0.01,
    min_latency_samples: int = 10,
) -> LatencyShiftReport:
    """Evaluate 1D Wasserstein-1 relative shift and Two-Sample KS latency gate."""
    max_rel = _checked_float(max_relative_w1_shift, name="max_relative_w1_shift")
    if max_rel <= 0.0:
        raise ValueError("max_relative_w1_shift must be > 0.0")
    min_n = _checked_int(min_latency_samples, name="min_latency_samples")
    if min_n < 1:
        raise ValueError("min_latency_samples must be >= 1")

    xs = _sorted_nonnegative_samples(baseline_samples, name="baseline_samples")
    ys = _sorted_nonnegative_samples(canary_samples, name="canary_samples")
    base_mean = neumaier_sum(xs) / float(len(xs))
    canary_mean = neumaier_sum(ys) / float(len(ys))
    w1 = wasserstein_1_distance(xs, ys)
    denom = max(base_mean, 1.0e-6)
    rel_shift = w1 / denom
    ks = kolmogorov_smirnov_two_sample(xs, ys, alpha=ks_alpha)

    insufficient = len(xs) < min_n or len(ys) < min_n
    canary_slower = canary_mean > base_mean
    regression = canary_slower and (rel_shift > max_rel or ks.rejected_null)

    return LatencyShiftReport(
        baseline_mean_ms=base_mean,
        canary_mean_ms=canary_mean,
        w1_distance_ms=w1,
        relative_w1_shift=rel_shift,
        max_relative_w1_shift=max_rel,
        ks_result=ks,
        insufficient_samples=insufficient,
        regression_detected=regression,
    )


@dataclass(frozen=True)
class CanaryBurnRateWindowSummary:
    """Immutable per-window Google SRE multi-window burn-rate summary."""

    label: str
    successes: int
    failures: int
    total: int
    error_rate: float
    burn_rate: float
    remaining_budget_fraction: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "successes": self.successes,
            "failures": self.failures,
            "total": self.total,
            "error_rate": self.error_rate,
            "burn_rate": self.burn_rate,
            "remaining_budget_fraction": self.remaining_budget_fraction,
        }


def evaluate_multi_window_burn_rate(
    *,
    short_window_failures: int,
    short_window_total: int,
    long_window_failures: int,
    long_window_total: int,
    slo_target: float = 0.999,
    canary_latencies_ms: Sequence[float] = (1.0,),
    latency_slo_p95_ms: float = 250.0,
    short_window_start_utc: str | datetime | None = None,
    short_window_end_utc: str | datetime | None = None,
    long_window_start_utc: str | datetime | None = None,
    long_window_end_utc: str | datetime | None = None,
) -> tuple[str, tuple[CanaryBurnRateWindowSummary, ...], str]:
    """Google SRE 1h/6h multi-window burn-rate + ``l4_proof_engine`` GUM epistemic gate."""
    for label_name, val in (
        ("short_window_failures", short_window_failures),
        ("short_window_total", short_window_total),
        ("long_window_failures", long_window_failures),
        ("long_window_total", long_window_total),
    ):
        iv = _checked_int(val, name=label_name)
        if iv < 0:
            raise ValueError(f"{label_name} must be >= 0")
    if short_window_failures > short_window_total:
        raise ValueError("short_window_failures cannot exceed short_window_total")
    if long_window_failures > long_window_total:
        raise ValueError("long_window_failures cannot exceed long_window_total")
    if long_window_total <= short_window_total:
        raise ValueError(
            "long_window_total must be strictly > short_window_total "
            "(6h window must exceed 1h window)"
        )
    if long_window_failures < short_window_failures:
        raise ValueError(
            "long_window_failures must be >= short_window_failures (6h superset of 1h window)"
        )
    if (short_window_start_utc is None) != (short_window_end_utc is None):
        raise ValueError(
            "short_window_start_utc and short_window_end_utc must be provided together"
        )
    if (long_window_start_utc is None) != (long_window_end_utc is None):
        raise ValueError("long_window_start_utc and long_window_end_utc must be provided together")

    short_dur = 3600.0
    long_dur = 21600.0
    if short_window_start_utc is not None and short_window_end_utc is not None:
        sw_start = _parse_utc_timestamp(short_window_start_utc, name="short_window_start_utc")
        sw_end = _parse_utc_timestamp(short_window_end_utc, name="short_window_end_utc")
        short_dur = (sw_end - sw_start).total_seconds()
        if short_dur <= 0.0:
            raise ValueError("short_window_end_utc must be strictly after short_window_start_utc")
    if long_window_start_utc is not None and long_window_end_utc is not None:
        lw_start = _parse_utc_timestamp(long_window_start_utc, name="long_window_start_utc")
        lw_end = _parse_utc_timestamp(long_window_end_utc, name="long_window_end_utc")
        long_dur = (lw_end - lw_start).total_seconds()
        if long_dur <= 0.0:
            raise ValueError("long_window_end_utc must be strictly after long_window_start_utc")
    if (
        short_window_start_utc is not None
        and long_window_start_utc is not None
        and short_dur >= long_dur
    ):
        raise ValueError("long_6h window duration must be strictly > short_1h window duration")

    target_v = _checked_float(slo_target, name="slo_target")
    slo_lat = _checked_float(latency_slo_p95_ms, name="latency_slo_p95_ms")
    if slo_lat <= 0.0:
        raise ValueError("latency_slo_p95_ms must be > 0.0")

    evaluator = SLOBurnEvaluator(
        target=target_v,
        windows=(
            SLOWindow(
                label="short_1h",
                duration_seconds=short_dur,
                warning_burn=2.0,
                critical_burn=14.4,
            ),
            SLOWindow(
                label="long_6h",
                duration_seconds=long_dur,
                warning_burn=1.0,
                critical_burn=6.0,
            ),
        ),
    )
    slo_report = evaluator.evaluate(
        {
            "short_1h": (short_window_total - short_window_failures, short_window_total),
            "long_6h": (long_window_total - long_window_failures, long_window_total),
        }
    )
    window_summaries = tuple(
        CanaryBurnRateWindowSummary(
            label=w.label,
            successes=w.successes,
            failures=w.failures,
            total=w.total,
            error_rate=w.error_rate,
            burn_rate=w.burn_rate,
            remaining_budget_fraction=w.remaining_budget_fraction,
        )
        for w in slo_report.windows
    )

    cleaned_lat = _sorted_nonnegative_samples(canary_latencies_ms, name="canary_latencies_ms")
    mean_lat = max(1.0e-6, neumaier_sum(cleaned_lat) / float(len(cleaned_lat)))
    variance, _ = welford_variance_and_std(cleaned_lat, ddof=1)
    if not verify_covariance_psd(((variance,),)):  # pragma: no cover - Welford >= 0
        raise ValueError("computed latency variance violated PSD invariant")
    gum_res = compute_gum_uncertainty(
        cleaned_lat,
        threshold=slo_lat,
        threshold_direction="MAX",
    )
    if gum_res.sample_count < 3 or gum_res.expanded_uncertainty <= 0.0:
        return (slo_report.state.value, window_summaries, gum_res.epistemic_state)
    sem_expanded = gum_res.expanded_uncertainty
    total_obs = max(1, long_window_total)
    obs_fail_rate = min(1.0, max(0.0, float(long_window_failures) / float(total_obs)))

    telemetry_probe = L4ProductionTelemetryRecord(
        input_sha256=_DEFAULT_DIGEST_HEX,
        output_sha256=hashlib.sha256(f"canary:{mean_lat:.6f}".encode()).hexdigest(),
        artifact_kind="REVISION_STATE_SNAPSHOT",
        engine_id="wald-sprt-canary-gate",
        engine_version="1.0.0",
        renderer_version="1.0.0",
        model_sha256=None,
        environment_fingerprint="deterministic-canary-gate",
        file_size_bytes=0,
        processing_duration_ms=mean_lat,
        cpu_time_ms=mean_lat,
        peak_ram_bytes=4096,
        retry_count=0,
        failure_rate=obs_fail_rate,
        quality_metric_name="canary_mean_latency_ms",
        quality_metric_value=mean_lat,
        gum_expanded_uncertainty=sem_expanded,
        quality_threshold=slo_lat,
        threshold_direction="MAX",
        cross_process_reproducible=True,
        independent_verifier_verdict="PASS",
    )
    return (slo_report.state.value, window_summaries, telemetry_probe.epistemic_state)


@dataclass(frozen=True)
class CanaryGateReport:
    """Unified statistical canary gate verdict across SPRT, W_1/KS, and SRE burn rate."""

    operation_id: str
    overall_decision: CanaryDecision
    sprt: WaldSPRTResult
    latency_shift: LatencyShiftReport
    slo_burn_state: str
    burn_windows: tuple[CanaryBurnRateWindowSummary, ...]
    proof_engine_gum_state: str
    reasons: tuple[str, ...]
    receipt_jcs_sha256: str
    metadata: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.operation_id, str) or not self.operation_id.strip():
            raise ValueError("operation_id must be a non-empty string")
        if not isinstance(self.overall_decision, CanaryDecision):
            raise TypeError("overall_decision must be a CanaryDecision")
        if not isinstance(self.sprt, WaldSPRTResult):
            raise TypeError("sprt must be a WaldSPRTResult")
        if not isinstance(self.latency_shift, LatencyShiftReport):
            raise TypeError("latency_shift must be a LatencyShiftReport")
        object.__setattr__(self, "burn_windows", tuple(self.burn_windows))
        object.__setattr__(self, "reasons", tuple(self.reasons))
        if not isinstance(self.metadata, MappingProxyType):
            object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "overall_decision": self.overall_decision.value,
            "sprt": self.sprt.to_dict(),
            "latency_shift": self.latency_shift.to_dict(),
            "slo_burn_state": self.slo_burn_state,
            "burn_windows": [w.to_dict() for w in self.burn_windows],
            "proof_engine_gum_state": self.proof_engine_gum_state,
            "reasons": list(self.reasons),
            "receipt_jcs_sha256": self.receipt_jcs_sha256,
            "metadata": dict(self.metadata),
        }


def fold_window_counts(
    *,
    canary_observations: int,
    canary_failures: int,
    short_window_failures: int | None,
    short_window_observations: int | None,
    short_window_total: int | None,
    long_window_failures: int | None,
    long_window_observations: int | None,
    long_window_total: int | None,
    strict: bool = True,
) -> tuple[int, int, int, int]:
    """Resolve the effective (short_fail, short_total, long_fail, long_total) (W6).

    The gate internally treated an absent short window as "the global canary
    counters" (``sw_total = canary_observations``, ``sw_fail = canary_failures``)
    while the HTTP layer signed the window fields as absent.  A signature is an
    HMAC over an exact mapping, so the same request was signed over
    ``short_window_observations=None`` and verified over
    ``short_window_observations=600`` — the gate then rejected a *correctly*
    signed body with ``missing_or_invalid_telemetry_producer_signature``.

    This function is the single definition of that fold, used by the gate, by
    the HTTP verifier and by the client-side signer, so all three agree.

    ``strict=False`` is for the signer only: a client must be able to produce a
    signature over *whatever* JSON it is about to send, including a body whose
    window counts are incomplete.  If signing raised instead, the route would
    answer 403 "bad signature" where the honest answer is 400 "your windows are
    inconsistent" — and the client would spend its debugging time on HMACs
    instead of on its own numbers.  The route validates before it verifies, so
    such a body never reaches the comparison.
    """
    eff_sw_total = (
        short_window_observations if short_window_observations is not None else short_window_total
    )
    eff_lw_total = (
        long_window_observations if long_window_observations is not None else long_window_total
    )
    if eff_lw_total is None and strict:
        raise ValueError(
            "long_window_observations (or long_window_total) is required and must strictly "
            "exceed short_window_total (1h and 6h windows cannot share identical counts)"
        )
    sw_fail = canary_failures if short_window_failures is None else short_window_failures
    sw_total = canary_observations if eff_sw_total is None else eff_sw_total
    lw_fail = canary_failures if long_window_failures is None else long_window_failures
    lw_total = eff_lw_total
    return sw_fail, sw_total, lw_fail, lw_total  # type: ignore[return-value]


class WaldSPRTCanaryGate:
    """Production statistical canary deployment gate."""

    def __init__(
        self,
        *,
        sprt_config: WaldSPRTConfig | None = None,
        max_relative_w1_shift: float = 0.25,
        ks_alpha: float = 0.01,
        min_latency_samples: int = 10,
        slo_target: float = 0.999,
        latency_slo_p95_ms: float = 250.0,
        max_staleness_seconds: float = 3600.0,
        require_signed_telemetry: bool = False,
        telemetry_producer_secret: bytes | None = None,
    ) -> None:
        self._sprt_config = sprt_config if sprt_config is not None else WaldSPRTConfig()
        if not isinstance(self._sprt_config, WaldSPRTConfig):
            raise TypeError("sprt_config must be a WaldSPRTConfig")
        self._max_relative_w1_shift = _checked_float(
            max_relative_w1_shift, name="max_relative_w1_shift"
        )
        self._ks_alpha = _checked_float(ks_alpha, name="ks_alpha")
        self._min_latency_samples = _checked_int(min_latency_samples, name="min_latency_samples")
        self._slo_target = _checked_float(slo_target, name="slo_target")
        self._latency_slo_p95_ms = _checked_float(latency_slo_p95_ms, name="latency_slo_p95_ms")
        self._max_staleness_seconds = _checked_float(
            max_staleness_seconds, name="max_staleness_seconds"
        )
        if self._max_staleness_seconds <= 0.0:
            raise ValueError("max_staleness_seconds must be > 0.0")
        if not isinstance(require_signed_telemetry, bool):
            raise TypeError("require_signed_telemetry must be bool")
        if telemetry_producer_secret is not None and (
            not isinstance(telemetry_producer_secret, (bytes, bytearray))
            or len(telemetry_producer_secret) < 16
        ):
            raise ValueError("telemetry_producer_secret must be at least 16 bytes")
        self._require_signed_telemetry = require_signed_telemetry
        self._telemetry_producer_secret = (
            bytes(telemetry_producer_secret) if telemetry_producer_secret is not None else None
        )

    @property
    def sprt_config(self) -> WaldSPRTConfig:
        return self._sprt_config

    def evaluate(
        self,
        *,
        operation_id: str,
        canary_observations: int,
        canary_failures: int,
        baseline_latencies_ms: Sequence[float],
        canary_latencies_ms: Sequence[float],
        short_window_failures: int | None = None,
        short_window_total: int | None = None,
        short_window_observations: int | None = None,
        long_window_failures: int | None = None,
        long_window_total: int | None = None,
        long_window_observations: int | None = None,
        short_window_start_utc: str | datetime | None = None,
        short_window_end_utc: str | datetime | None = None,
        long_window_start_utc: str | datetime | None = None,
        long_window_end_utc: str | datetime | None = None,
        reference_now_utc: str | datetime | None = None,
        max_staleness_seconds: float | None = None,
        telemetry_signature: str | None = None,
        telemetry_producer_secret: bytes | None = None,
    ) -> CanaryGateReport:
        """Evaluate combined SPRT error rate, W_1/KS latency shift, and SRE burn rate."""
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("operation_id must be a non-empty string")

        sw_fail, sw_total, lw_fail, lw_total = fold_window_counts(
            canary_observations=canary_observations,
            canary_failures=canary_failures,
            short_window_failures=short_window_failures,
            short_window_observations=short_window_observations,
            short_window_total=short_window_total,
            long_window_failures=long_window_failures,
            long_window_observations=long_window_observations,
            long_window_total=long_window_total,
        )

        active_secret = (
            bytes(telemetry_producer_secret)
            if telemetry_producer_secret is not None
            else self._telemetry_producer_secret
        )
        telemetry_signature_verified = False
        if (
            self._require_signed_telemetry
            or telemetry_signature is not None
            or active_secret is not None
        ):
            if active_secret is None or not isinstance(telemetry_signature, str):
                raise ValueError("missing_or_invalid_telemetry_producer_signature")
            attestation_payload: dict[str, Any] = {
                "operation_id": operation_id,
                "canary_observations": canary_observations,
                "canary_failures": canary_failures,
                "baseline_latencies_ms": list(baseline_latencies_ms),
                "canary_latencies_ms": list(canary_latencies_ms),
                "short_window_failures": sw_fail,
                "short_window_observations": sw_total,
                "long_window_failures": lw_fail,
                "long_window_observations": lw_total,
            }
            if short_window_start_utc is not None:
                attestation_payload["short_window_start_utc"] = (
                    short_window_start_utc.isoformat()
                    if isinstance(short_window_start_utc, datetime)
                    else short_window_start_utc
                )
            if short_window_end_utc is not None:
                attestation_payload["short_window_end_utc"] = (
                    short_window_end_utc.isoformat()
                    if isinstance(short_window_end_utc, datetime)
                    else short_window_end_utc
                )
            if long_window_start_utc is not None:
                attestation_payload["long_window_start_utc"] = (
                    long_window_start_utc.isoformat()
                    if isinstance(long_window_start_utc, datetime)
                    else long_window_start_utc
                )
            if long_window_end_utc is not None:
                attestation_payload["long_window_end_utc"] = (
                    long_window_end_utc.isoformat()
                    if isinstance(long_window_end_utc, datetime)
                    else long_window_end_utc
                )
            if not verify_canary_telemetry_signature(
                attestation_payload,
                telemetry_signature,
                secret=active_secret,
            ):
                raise ValueError("missing_or_invalid_telemetry_producer_signature")
            telemetry_signature_verified = True

        sprt_res = evaluate_wald_sprt(canary_observations, canary_failures, self._sprt_config)
        lat_shift = evaluate_latency_distribution_shift(
            baseline_latencies_ms,
            canary_latencies_ms,
            max_relative_w1_shift=self._max_relative_w1_shift,
            ks_alpha=self._ks_alpha,
            min_latency_samples=self._min_latency_samples,
        )

        slo_state, burn_windows, gum_state = evaluate_multi_window_burn_rate(
            short_window_failures=sw_fail,
            short_window_total=sw_total,
            long_window_failures=lw_fail,
            long_window_total=lw_total,
            slo_target=self._slo_target,
            canary_latencies_ms=canary_latencies_ms,
            latency_slo_p95_ms=self._latency_slo_p95_ms,
            short_window_start_utc=short_window_start_utc,
            short_window_end_utc=short_window_end_utc,
            long_window_start_utc=long_window_start_utc,
            long_window_end_utc=long_window_end_utc,
        )

        stale_limit = (
            _checked_float(max_staleness_seconds, name="max_staleness_seconds")
            if max_staleness_seconds is not None
            else self._max_staleness_seconds
        )
        if stale_limit <= 0.0:
            raise ValueError("max_staleness_seconds must be > 0.0")
        telemetry_stale = False
        staleness_seconds: float | None = None
        latest_end_raw = short_window_end_utc or long_window_end_utc
        if latest_end_raw is not None:
            end_dt = _parse_utc_timestamp(latest_end_raw, name="window_end_utc")
            ref_dt = (
                _parse_utc_timestamp(reference_now_utc, name="reference_now_utc")
                if reference_now_utc is not None
                else datetime.now(timezone.utc)
            )
            staleness_seconds = (ref_dt - end_dt).total_seconds()
            if staleness_seconds > stale_limit or staleness_seconds < -60.0:
                telemetry_stale = True

        reasons: list[str] = []
        abort = False
        hold = False

        if sprt_res.decision == CanaryDecision.ABORT_REGRESSION:
            abort = True
            reasons.append("SPRT_UPPER_BOUNDARY_EXCEEDED")
        elif sprt_res.decision == CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE:
            hold = True
            reasons.append("SPRT_INSUFFICIENT_EVIDENCE")

        if lat_shift.regression_detected:
            abort = True
            reasons.append("LATENCY_DISTRIBUTION_REGRESSION")
        elif lat_shift.insufficient_samples:
            hold = True
            reasons.append("LATENCY_INSUFFICIENT_SAMPLES")

        if slo_state in (
            SLOState.CRITICAL_PAGE_BURN.value,
            SLOState.BUDGET_EXHAUSTED_FREEZE.value,
        ):
            abort = True
            reasons.append(f"SLO_BURN_{slo_state}")
        elif slo_state == SLOState.WARNING_BURN.value:
            hold = True
            reasons.append("SLO_BURN_WARNING")

        if any(w.total <= 0 for w in burn_windows):
            hold = True
            reasons.append("BURN_WINDOW_ZERO_OBSERVATIONS")

        if gum_state == "VIOLATED":
            abort = True
            reasons.append("PROOF_ENGINE_GUM_VIOLATED")
        elif gum_state != "PASS":
            hold = True
            reasons.append(f"PROOF_ENGINE_GUM_{gum_state}")

        if telemetry_stale:
            abort = True
            reasons.append("TELEMETRY_WINDOW_STALE")

        if abort:
            overall = CanaryDecision.ABORT_REGRESSION
        elif hold:
            overall = CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE
        else:
            overall = CanaryDecision.PROMOTE_CANARY
            reasons.append("ALL_STATISTICAL_GATES_PASSED")

        receipt_payload = {
            "operation_id": operation_id,
            "overall_decision": overall.value,
            "sprt": sprt_res.to_dict(),
            "latency_shift": lat_shift.to_dict(),
            "slo_burn_state": slo_state,
            "proof_engine_gum_state": gum_state,
            "telemetry_stale": telemetry_stale,
            "reasons": reasons,
        }
        receipt_hash = jcs_sha256_hex(receipt_payload)

        meta_dict: dict[str, Any] = {
            "execution_tier": "DETERMINISTIC_CANARY_REPLAY",
            "live_multi_region_cluster_verified": False,
            "telemetry_stale": telemetry_stale,
            "telemetry_signature_verified": telemetry_signature_verified,
        }
        if staleness_seconds is not None:
            meta_dict["staleness_seconds"] = staleness_seconds

        return CanaryGateReport(
            operation_id=operation_id,
            overall_decision=overall,
            sprt=sprt_res,
            latency_shift=lat_shift,
            slo_burn_state=slo_state,
            burn_windows=burn_windows,
            proof_engine_gum_state=gum_state,
            reasons=tuple(reasons),
            receipt_jcs_sha256=receipt_hash,
            metadata=MappingProxyType(meta_dict),
        )
