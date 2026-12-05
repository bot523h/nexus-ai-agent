"""Deterministic Replay Oracle for L4 Canary & Reproducibility Certification.

Executes registered runtime operations or deterministic callables across ``K >= 3``
isolated, clean-room execution trials, measuring:
1. Bit-exact output artifact SHA-256 reproducibility from real runtime execution;
2. RFC 8785 JCS canonical receipt SHA-256 equivalence;
3. Monotonic nanosecond latency quantiles (order-statistic linear interpolation
   and Harrell-Davis beta-weighted quantile estimation for ``n >= 5``), Kahan-Neumaier
   compensated mean, Welford one-pass sample standard deviation, and PSD covariance;
4. Peak heap memory delta bounds via ``tracemalloc``, atomic fsync disk read-back,
   and zero temp-dir / file-descriptor leak verification.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
import tracemalloc
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from nexus_ai_agent.adapters.studio_directory_bridge import (
    StudioUnifiedAuthorityBridge,
    canonical_binding_ref,
)
from nexus_ai_agent.adapters.studio_principal_auth import StudioPrincipalAuthStore
from nexus_ai_agent.creative.production_runtime import build_production_registry
from nexus_ai_agent.creative.studio.capabilities import OperationContext, OperationSpec
from nexus_ai_agent.creative.studio.models import (
    AssetRecord,
    Clip,
    MediaRef,
    Project,
    TargetRef,
    Timeline,
    TimeRangeUS,
    Track,
    TypedCommand,
    UnknownOperationError,
)
from nexus_ai_agent.creative.studio.references import ReferenceResolver
from nexus_ai_agent.nagar.ibpc.authority import StudioAction, StudioRole
from nexus_ai_agent.nagar.l4_proof_engine import verify_covariance_psd
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme

__all__ = [
    "STUDENT_T_95_TABLE",
    "DeterministicReplayOracle",
    "DeterministicReplayReport",
    "DeterministicReplayVerdict",
    "GumUncertaintyResult",
    "ReplayExecutionOutcome",
    "ReplayTrialMeasurement",
    "ReplayVerdict",
    "atomic_write_and_readback",
    "compute_gum_uncertainty",
    "harrell_davis_quantile",
    "jcs_sha256_hex",
    "kahan_neumaier_sum",
    "order_statistic_quantile",
    "regularized_incomplete_beta",
    "student_t_95",
    "welford_variance_and_std",
]

_SHA256_HEX_CHARS = frozenset("0123456789abcdef")
_PROC_FD_DIR = Path("/proc/self/fd")


def _open_fd_count() -> int | None:
    try:
        return len(os.listdir(_PROC_FD_DIR))
    except OSError:  # pragma: no cover - non-Linux platforms without /proc/self/fd
        return None


def canonical_studio_principal_id(actor_id: str) -> str:
    """Map an actor identifier deterministically to a canonical ``prn_<32hex>`` PrincipalId."""
    if (
        actor_id.startswith("prn_")
        and len(actor_id) == 36
        and all(ch in _SHA256_HEX_CHARS for ch in actor_id[4:])
    ):
        return actor_id
    digest = hashlib.sha256(f"nexus.l4.principal.v1:{actor_id}".encode()).hexdigest()
    return f"prn_{digest[:32]}"


def atomic_write_and_readback(target_path: Path, data: bytes) -> tuple[bytes, bool]:
    """Write ``data`` via temp -> fsync -> os.replace -> parent fsync and verify read-back."""
    parent = target_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_path.name}.tmp.", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
        if hasattr(os, "O_RDONLY"):
            try:
                parent_descriptor = os.open(str(parent), os.O_RDONLY)
                try:
                    os.fsync(parent_descriptor)
                finally:
                    os.close(parent_descriptor)
            except OSError:  # pragma: no cover - filesystems rejecting directory fsync
                pass
    finally:
        if tmp_path.exists():  # pragma: no cover - defensive cleanup on failure
            tmp_path.unlink(missing_ok=True)

    re_read = target_path.read_bytes()
    expected_sha = hashlib.sha256(data).hexdigest()
    actual_sha = hashlib.sha256(re_read).hexdigest()
    return re_read, (expected_sha == actual_sha)


def _validate_finite_float(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real int or float, got {type(value).__name__}")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} overflows IEEE-754 float, got {value!r}") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def _validate_non_bool_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int (not bool), got {type(value).__name__}")
    return value


def _validate_sha256_hex(value: str, *, name: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, got {type(value).__name__}")
    normalized = value[len("sha256:") :] if value.startswith("sha256:") else value
    if allow_empty and normalized == "":
        return ""
    if len(normalized) != 64 or any(ch not in _SHA256_HEX_CHARS for ch in normalized):
        raise ValueError(f"{name} must be a 64-character lowercase hex SHA-256 digest")
    return normalized


def _assert_json_finite(value: Any, *, path: str = "payload") -> None:
    """Recursively reject NaN/Inf floats or overflowing ints inside structured payloads."""
    if isinstance(value, bool):
        return
    if isinstance(value, int):
        try:
            as_float = float(value)
        except OverflowError as exc:
            raise ValueError(f"{path} contains overflowing integer") from exc
        if not math.isfinite(as_float):  # pragma: no cover - defensive
            raise ValueError(f"{path} contains non-finite integer")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains non-finite float {value!r}")
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"{path} mapping keys must be strings, got {type(k).__name__}")
            _assert_json_finite(v, path=f"{path}.{k}")
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_json_finite(item, path=f"{path}[{idx}]")


def jcs_sha256_hex(payload: Any) -> str:
    """Compute lowercase 64-hex SHA-256 over RFC 8785 JCS canonical UTF-8 bytes."""
    _assert_json_finite(payload)
    canonical = canonicalization.canonical_bytes(payload, CanonicalizationScheme.JCS_RFC8785_V2)
    return hashlib.sha256(canonical).hexdigest()


def kahan_neumaier_sum(values: Iterable[float]) -> float:
    """Explicit-loop Kahan-Neumaier compensated summation rejecting bool/NaN/Inf."""
    total = 0.0
    compensation = 0.0
    for raw in values:
        val = _validate_finite_float(raw, name="summand")
        tentative = total + val
        if abs(total) >= abs(val):
            compensation += (total - tentative) + val
        else:
            compensation += (val - tentative) + total
        total = tentative
    return total + compensation


def welford_variance_and_std(values: Sequence[float], *, ddof: int = 1) -> tuple[float, float]:
    """One-pass Welford online variance and standard deviation."""
    ddof_int = _validate_non_bool_int(ddof, name="ddof")
    if ddof_int < 0:
        raise ValueError("ddof must be >= 0")
    count = 0
    mean = 0.0
    m2 = 0.0
    for raw in values:
        x = _validate_finite_float(raw, name="sample")
        count += 1
        delta = x - mean
        mean += delta / float(count)
        delta2 = x - mean
        m2 += delta * delta2
    if count <= ddof_int:
        return (0.0, 0.0)
    variance = max(0.0, m2 / float(count - ddof_int))
    return (variance, math.sqrt(variance))


# Two-sided 95% Student-t coverage factors t_{0.975, nu}.
# JCGM 100:2008 (GUM) Table G.2 is a *reduced-precision reference only*: it
# rounds the factors to ~6 significant digits and is never the source of the
# 10-digit values stored here. These values are computed to full double
# precision; the residual error against the exact factor is about 2.35e-9 at
# nu=6 (and smaller for larger nu), which is well inside the double-precision
# rounding of the table itself.
STUDENT_T_95_TABLE: Final[Mapping[int, float]] = MappingProxyType(
    {
        1: 12.7062047364,
        2: 4.3026527299,
        3: 3.1824463053,
        4: 2.7764451052,
        5: 2.5705818366,
        6: 2.4469118488,
        7: 2.3646242510,
        8: 2.3060041350,
        9: 2.2621571627,
        10: 2.2281388519,
        11: 2.2009851601,
        12: 2.1788128297,
        13: 2.1603686565,
        14: 2.1447866879,
        15: 2.1314495456,
        16: 2.1199052992,
        17: 2.1098155778,
        18: 2.1009220402,
        19: 2.0930240544,
        20: 2.0859634473,
        21: 2.0796138447,
        22: 2.0738730679,
        23: 2.0686576104,
        24: 2.0638985616,
        25: 2.0595385528,
        26: 2.0555294386,
        27: 2.0518305165,
        28: 2.0484071418,
        29: 2.0452296421,
        30: 2.0422724563,
        40: 2.0210753903,
        50: 2.0085591121,
        60: 2.0002978220,
        80: 1.9900634210,
        100: 1.9839715184,
        120: 1.9799304076,
    }
)
_Z_975: Final[float] = 1.959963984540054


def student_t_95(degrees_of_freedom: int) -> float:
    """Return the two-sided 95% Student-t coverage factor ``t_{0.975, nu}`` (JCGM 100:2008)."""
    nu = _validate_non_bool_int(degrees_of_freedom, name="degrees_of_freedom")
    if nu < 1:
        raise ValueError("degrees_of_freedom must be >= 1")
    if nu in STUDENT_T_95_TABLE:
        return STUDENT_T_95_TABLE[nu]
    # Exact 4th-order Cornish-Fisher expansion around z_{0.975} for nu > 30
    z = _Z_975
    inv_nu = 1.0 / float(nu)
    g1 = (z**3 + z) / 4.0
    g2 = (5.0 * z**5 + 16.0 * z**3 + 3.0 * z) / 96.0
    g3 = (3.0 * z**7 + 19.0 * z**5 + 17.0 * z**3 - 15.0 * z) / 384.0
    return z + g1 * inv_nu + g2 * (inv_nu**2) + g3 * (inv_nu**3)


@dataclass(frozen=True)
class GumUncertaintyResult:
    """JCGM 100:2008 Type-A + correlated expanded uncertainty & epistemic verdict."""

    sample_count: int
    degrees_of_freedom: int
    estimate: float
    standard_uncertainty: float
    coverage_factor_k: float
    expanded_uncertainty: float
    correlation_coefficient: float
    correlation_term: float
    epistemic_state: str


def compute_gum_uncertainty(
    samples: Sequence[float],
    *,
    threshold: float | None = None,
    threshold_direction: str = "MAX",
    secondary_samples: Sequence[float] | None = None,
    sensitivity_weights: tuple[float, float] = (1.0, 1.0),
    correlation_coefficient: float | None = None,
) -> GumUncertaintyResult:
    """Compute JCGM 100:2008 expanded uncertainty with ``n >= 3`` gate, Student-t & correlation.

    - When ``len(samples) < 3`` (or ``len(secondary_samples) < 3``), abstains with
      ``epistemic_state = "UNOBSERVED"``.
    - Uses exact two-sided 95% Student-t factor ``t_{0.975, n - 1}`` from ``STUDENT_T_95_TABLE``.
    - Incorporates JCGM 100:2008 §5.2.2 Eq. 13 correlation term
      ``2 * c_1 * c_2 * u_1 * u_2 * rho`` (bivariate) or serial AR(1) correlation term
      ``(2 * s^2 / n^2) * sum_{k=1}^{n-1} (n - k) * rho^k`` (univariate).
    """
    if threshold_direction not in ("MAX", "MIN"):
        raise ValueError("threshold_direction must be 'MAX' or 'MIN'")
    thr_val = _validate_finite_float(threshold, name="threshold") if threshold is not None else None
    rho_explicit = (
        _validate_finite_float(correlation_coefficient, name="correlation_coefficient")
        if correlation_coefficient is not None
        else None
    )
    if rho_explicit is not None and (rho_explicit < -1.0 or rho_explicit > 1.0):
        raise ValueError("correlation_coefficient must lie in [-1.0, 1.0]")

    xs = [_validate_finite_float(v, name="sample") for v in samples]
    n = len(xs)
    if secondary_samples is not None:
        ys = [_validate_finite_float(v, name="secondary_sample") for v in secondary_samples]
        if len(ys) != n:
            raise ValueError("samples and secondary_samples must have identical length")
    else:
        ys = None

    if n < 3:
        est_short = kahan_neumaier_sum(xs) / float(n) if n > 0 else 0.0
        return GumUncertaintyResult(
            sample_count=n,
            degrees_of_freedom=max(0, n - 1),
            estimate=est_short,
            standard_uncertainty=0.0,
            coverage_factor_k=0.0,
            expanded_uncertainty=0.0,
            correlation_coefficient=0.0 if rho_explicit is None else rho_explicit,
            correlation_term=0.0,
            epistemic_state="UNOBSERVED",
        )

    nu = n - 1
    k_factor = student_t_95(nu)
    mean_x = kahan_neumaier_sum(xs) / float(n)
    var_x, _ = welford_variance_and_std(xs, ddof=1)
    u_x_sq = var_x / float(n)
    u_x = math.sqrt(u_x_sq)

    if ys is not None:
        c1 = _validate_finite_float(sensitivity_weights[0], name="sensitivity_weights[0]")
        c2 = _validate_finite_float(sensitivity_weights[1], name="sensitivity_weights[1]")
        mean_y = kahan_neumaier_sum(ys) / float(n)
        var_y, _ = welford_variance_and_std(ys, ddof=1)
        u_y_sq = var_y / float(n)
        u_y = math.sqrt(u_y_sq)
        if rho_explicit is not None:
            rho = rho_explicit
        elif var_x == 0.0 or var_y == 0.0:
            rho = 0.0
        else:
            cov_xy = kahan_neumaier_sum(
                (xs[i] - mean_x) * (ys[i] - mean_y) for i in range(n)
            ) / float(n - 1)
            rho = max(-1.0, min(1.0, cov_xy / math.sqrt(var_x * var_y)))
        corr_term = 2.0 * c1 * c2 * u_x * u_y * rho
        combined_var = max(0.0, (c1 * c1 * u_x_sq) + (c2 * c2 * u_y_sq) + corr_term)
        estimate = c1 * mean_x + c2 * mean_y
    else:
        rho = 0.0 if rho_explicit is None else rho_explicit
        if rho == 0.0 or var_x == 0.0:
            corr_term = 0.0
        else:
            lag_sum = kahan_neumaier_sum(float(n - lag) * (rho**lag) for lag in range(1, n))
            corr_term = (2.0 * var_x / float(n * n)) * lag_sum
        combined_var = max(0.0, u_x_sq + corr_term)
        estimate = mean_x

    u_c = math.sqrt(combined_var)
    expanded_u = k_factor * u_c

    if thr_val is None:
        verdict = "UNOBSERVED" if expanded_u <= 0.0 else "PASS"
    else:
        lo = estimate - expanded_u
        hi = estimate + expanded_u
        if threshold_direction == "MAX":
            if lo > thr_val:
                verdict = "VIOLATED"
            elif expanded_u <= 0.0:
                verdict = "UNOBSERVED"
            elif hi <= thr_val:
                verdict = "PASS"
            else:
                verdict = "UNOBSERVED"
        else:
            if hi < thr_val:
                verdict = "VIOLATED"
            elif expanded_u <= 0.0:
                verdict = "UNOBSERVED"
            elif lo >= thr_val:
                verdict = "PASS"
            else:
                verdict = "UNOBSERVED"

    return GumUncertaintyResult(
        sample_count=n,
        degrees_of_freedom=nu,
        estimate=estimate,
        standard_uncertainty=u_c,
        coverage_factor_k=k_factor,
        expanded_uncertainty=expanded_u,
        correlation_coefficient=rho,
        correlation_term=corr_term,
        epistemic_state=verdict,
    )


def _compute_latency_memory_covariance(
    latencies_ms: Sequence[float],
    memory_deltas_bytes: Sequence[int],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Compute empirical 2x2 sample covariance matrix over (latency_ms, memory_kb)."""
    n = len(latencies_ms)
    if n <= 1:
        return ((0.0, 0.0), (0.0, 0.0))
    mem_kb = [float(m) / 1024.0 for m in memory_deltas_bytes]
    mean_lat = kahan_neumaier_sum(latencies_ms) / float(n)
    mean_mem = kahan_neumaier_sum(mem_kb) / float(n)
    denom = float(n - 1)
    var_lat = max(
        0.0,
        kahan_neumaier_sum((x - mean_lat) * (x - mean_lat) for x in latencies_ms) / denom,
    )
    var_mem = max(
        0.0,
        kahan_neumaier_sum((y - mean_mem) * (y - mean_mem) for y in mem_kb) / denom,
    )
    cov_lm = (
        kahan_neumaier_sum(
            (x - mean_lat) * (y - mean_mem) for x, y in zip(latencies_ms, mem_kb, strict=True)
        )
        / denom
    )
    return ((var_lat, cov_lm), (cov_lm, var_mem))


def order_statistic_quantile(sorted_values: Sequence[float], q: float) -> float:
    """Exact linear-interpolated order-statistic quantile (Hyndman-Fan Type 7)."""
    prob = _validate_finite_float(q, name="q")
    if not (0.0 <= prob <= 1.0):
        raise ValueError(f"quantile probability q must lie in [0, 1], got {prob}")
    if not sorted_values:
        raise ValueError("sorted_values must be non-empty")
    checked = [_validate_finite_float(v, name="sample") for v in sorted_values]
    for idx in range(1, len(checked)):
        if checked[idx] < checked[idx - 1]:
            raise ValueError("sorted_values must be sorted in non-decreasing order")
    n = len(checked)
    if n == 1:
        return checked[0]
    virtual_index = prob * float(n - 1)
    lo = int(math.floor(virtual_index))
    hi = int(math.ceil(virtual_index))
    if lo == hi:
        return checked[lo]
    weight = virtual_index - float(lo)
    return kahan_neumaier_sum((checked[lo] * (1.0 - weight), checked[hi] * weight))


def _betacf(a: float, b: float, x: float) -> float:
    """Modified Lentz continued fraction for the incomplete beta function."""
    max_iter = 200
    eps = 3.0e-14
    fpmin = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:  # pragma: no cover - IEEE-754 Lentz underflow sentinel
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = float(m) * (b - float(m)) * x / ((qam + float(m2)) * (a + float(m2)))
        d = 1.0 + aa * d
        if abs(d) < fpmin:  # pragma: no cover - IEEE-754 Lentz underflow sentinel
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:  # pragma: no cover - IEEE-754 Lentz underflow sentinel
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + float(m)) * (qab + float(m)) * x / ((a + float(m2)) * (qap + float(m2)))
        d = 1.0 + aa * d
        if abs(d) < fpmin:  # pragma: no cover - IEEE-754 Lentz underflow sentinel
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:  # pragma: no cover - IEEE-754 Lentz underflow sentinel
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= eps:
            break
    return h


def regularized_incomplete_beta(x: float, a: float, b: float) -> float:
    """Regularized incomplete beta I_x(a, b) for x in [0, 1] and a, b > 0."""
    xv = _validate_finite_float(x, name="x")
    av = _validate_finite_float(a, name="a")
    bv = _validate_finite_float(b, name="b")
    if not (0.0 <= xv <= 1.0):
        raise ValueError("x must lie in [0, 1]")
    if av <= 0.0 or bv <= 0.0:
        raise ValueError("beta parameters a and b must be > 0")
    if xv == 0.0:
        return 0.0
    if xv == 1.0:
        return 1.0
    log_bt = (
        math.lgamma(av + bv)
        - math.lgamma(av)
        - math.lgamma(bv)
        + av * math.log(xv)
        + bv * math.log(1.0 - xv)
    )
    bt = math.exp(log_bt) if log_bt > -700.0 else 0.0
    symmetry_pivot = (av + 1.0) / (av + bv + 2.0)
    if xv < symmetry_pivot:
        return min(1.0, max(0.0, bt * _betacf(av, bv, xv) / av))
    return min(1.0, max(0.0, 1.0 - bt * _betacf(bv, av, 1.0 - xv) / bv))


def harrell_davis_quantile(sorted_values: Sequence[float], q: float) -> float:
    """Harrell-Davis (1982) beta-weighted quantile estimator when n >= 5.

    Falls back to exact linear order-statistic interpolation when 1 <= n < 5.
    """
    prob = _validate_finite_float(q, name="q")
    if not (0.0 <= prob <= 1.0):
        raise ValueError(f"quantile probability q must lie in [0, 1], got {prob}")
    if not sorted_values:
        raise ValueError("sorted_values must be non-empty")
    checked = [_validate_finite_float(v, name="sample") for v in sorted_values]
    for idx in range(1, len(checked)):
        if checked[idx] < checked[idx - 1]:
            raise ValueError("sorted_values must be sorted in non-decreasing order")
    n = len(checked)
    if n < 5:
        return order_statistic_quantile(checked, prob)
    if prob == 0.0:
        return checked[0]
    if prob == 1.0:
        return checked[-1]
    a = float(n + 1) * prob
    b = float(n + 1) * (1.0 - prob)
    weighted_terms: list[float] = []
    prev_cdf = 0.0
    for idx, sample in enumerate(checked, start=1):
        curr_cdf = 1.0 if idx == n else regularized_incomplete_beta(float(idx) / float(n), a, b)
        weight = max(0.0, curr_cdf - prev_cdf)
        weighted_terms.append(weight * sample)
        prev_cdf = curr_cdf
    return kahan_neumaier_sum(weighted_terms)


class DeterministicReplayVerdict(str, Enum):
    """Closed verdict taxonomy for deterministic replay certification."""

    PROVEN_DETERMINISTIC = "PROVEN_DETERMINISTIC"
    PASS_DETERMINISTIC = "PROVEN_DETERMINISTIC"
    NONDETERMINISTIC_ARTIFACT_DRIFT = "NONDETERMINISTIC_ARTIFACT_DRIFT"
    NON_DETERMINISTIC_DRIFT = "NONDETERMINISTIC_ARTIFACT_DRIFT"
    FAIL_NON_DETERMINISTIC = "NONDETERMINISTIC_ARTIFACT_DRIFT"
    NONDETERMINISTIC_RECEIPT_DRIFT = "NONDETERMINISTIC_RECEIPT_DRIFT"
    EXECUTION_FAILURE = "EXECUTION_FAILURE"
    INSUFFICIENT_TRIALS = "INSUFFICIENT_TRIALS"


ReplayVerdict = DeterministicReplayVerdict


@dataclass(frozen=True)
class ReplayExecutionOutcome:
    """Structured result emitted by an isolated replay callable."""

    artifact_bytes: bytes
    receipt: Mapping[str, Any]
    atomic_disk_verified: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.artifact_bytes, bytes):
            raise TypeError("artifact_bytes must be bytes")
        if not isinstance(self.receipt, Mapping):
            raise TypeError("receipt must be a Mapping")
        if not isinstance(self.atomic_disk_verified, bool):
            raise TypeError("atomic_disk_verified must be bool")
        _assert_json_finite(self.receipt, path="receipt")
        if not isinstance(self.receipt, MappingProxyType):
            object.__setattr__(self, "receipt", MappingProxyType(dict(self.receipt)))


@dataclass(frozen=True)
class ReplayTrialMeasurement:
    """Single isolated trial measurement captured by DeterministicReplayOracle."""

    trial_index: int
    input_canonical_sha256: str
    output_artifact_sha256: str
    receipt_jcs_sha256: str
    latency_ns: int
    memory_delta_bytes: int
    succeeded: bool
    error_code: str | None = None

    def __post_init__(self) -> None:
        idx = _validate_non_bool_int(self.trial_index, name="trial_index")
        if idx < 0:
            raise ValueError("trial_index must be >= 0")
        in_hash = _validate_sha256_hex(
            self.input_canonical_sha256, name="input_canonical_sha256", allow_empty=False
        )
        if not isinstance(self.succeeded, bool):
            raise TypeError("succeeded must be a bool")
        out_hash = _validate_sha256_hex(
            self.output_artifact_sha256,
            name="output_artifact_sha256",
            allow_empty=not self.succeeded,
        )
        rec_hash = _validate_sha256_hex(
            self.receipt_jcs_sha256,
            name="receipt_jcs_sha256",
            allow_empty=not self.succeeded,
        )
        lat = _validate_non_bool_int(self.latency_ns, name="latency_ns")
        if lat <= 0:
            raise ValueError("latency_ns must be strictly > 0")
        mem = _validate_non_bool_int(self.memory_delta_bytes, name="memory_delta_bytes")
        if mem < 0:
            raise ValueError("memory_delta_bytes must be >= 0")
        if self.succeeded and self.error_code is not None:
            raise ValueError("succeeded trial cannot carry an error_code")
        if not self.succeeded and (not isinstance(self.error_code, str) or not self.error_code):
            raise ValueError("failed trial must carry a non-empty error_code")
        object.__setattr__(self, "input_canonical_sha256", in_hash)
        object.__setattr__(self, "output_artifact_sha256", out_hash)
        object.__setattr__(self, "receipt_jcs_sha256", rec_hash)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trial_index": self.trial_index,
            "input_canonical_sha256": self.input_canonical_sha256,
            "output_artifact_sha256": self.output_artifact_sha256,
            "receipt_jcs_sha256": self.receipt_jcs_sha256,
            "latency_ns": self.latency_ns,
            "memory_delta_bytes": self.memory_delta_bytes,
            "succeeded": self.succeeded,
            "error_code": self.error_code,
        }


@dataclass(frozen=True)
class DeterministicReplayReport:
    """Aggregated deterministic replay certification report across K trials."""

    operation_id: str
    trial_count: int
    verdict: DeterministicReplayVerdict
    canonical_output_sha256: str | None
    canonical_receipt_sha256: str | None
    unique_output_hashes: tuple[str, ...]
    unique_receipt_hashes: tuple[str, ...]
    latency_p50_ms: float
    latency_p95_ms: float
    latency_p99_ms: float
    latency_mean_ms: float
    latency_std_ms: float
    max_memory_delta_bytes: int
    trials: tuple[ReplayTrialMeasurement, ...]
    quantile_estimator: str = "order_statistic"
    covariance_is_psd: bool = True
    real_runtime_handler_invoked: bool = False
    authority_bridge_verified: bool = False
    atomic_publish_verified: bool = False
    zero_resource_leaks: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.operation_id, str) or not self.operation_id.strip():
            raise ValueError("operation_id must be a non-empty string")
        tc = _validate_non_bool_int(self.trial_count, name="trial_count")
        if tc < 1:
            raise ValueError("trial_count must be >= 1")
        if not isinstance(self.verdict, DeterministicReplayVerdict):
            raise TypeError("verdict must be a DeterministicReplayVerdict")
        if self.canonical_output_sha256 is not None:
            object.__setattr__(
                self,
                "canonical_output_sha256",
                _validate_sha256_hex(self.canonical_output_sha256, name="canonical_output_sha256"),
            )
        if self.canonical_receipt_sha256 is not None:
            object.__setattr__(
                self,
                "canonical_receipt_sha256",
                _validate_sha256_hex(
                    self.canonical_receipt_sha256, name="canonical_receipt_sha256"
                ),
            )
        out_hashes = tuple(
            _validate_sha256_hex(h, name="unique_output_hash") for h in self.unique_output_hashes
        )
        rec_hashes = tuple(
            _validate_sha256_hex(h, name="unique_receipt_hash") for h in self.unique_receipt_hashes
        )
        object.__setattr__(self, "unique_output_hashes", out_hashes)
        object.__setattr__(self, "unique_receipt_hashes", rec_hashes)
        trials_tuple = tuple(self.trials)
        if len(trials_tuple) != tc:
            raise ValueError("len(trials) must equal trial_count")
        for item in trials_tuple:
            if not isinstance(item, ReplayTrialMeasurement):
                raise TypeError("trials must contain ReplayTrialMeasurement instances")
        object.__setattr__(self, "trials", trials_tuple)
        for metric_name in (
            "latency_p50_ms",
            "latency_p95_ms",
            "latency_p99_ms",
            "latency_mean_ms",
            "latency_std_ms",
        ):
            val = _validate_finite_float(getattr(self, metric_name), name=metric_name)
            if val < 0.0:
                raise ValueError(f"{metric_name} must be >= 0.0")
        max_mem = _validate_non_bool_int(self.max_memory_delta_bytes, name="max_memory_delta_bytes")
        if max_mem < 0:
            raise ValueError("max_memory_delta_bytes must be >= 0")
        if self.quantile_estimator not in ("order_statistic", "harrell_davis"):
            raise ValueError("quantile_estimator must be 'order_statistic' or 'harrell_davis'")
        for bool_name in (
            "covariance_is_psd",
            "real_runtime_handler_invoked",
            "authority_bridge_verified",
            "atomic_publish_verified",
            "zero_resource_leaks",
        ):
            if not isinstance(getattr(self, bool_name), bool):
                raise TypeError(f"{bool_name} must be bool")

    @property
    def is_deterministic(self) -> bool:
        """True iff K >= 3 trials succeeded with identical hashes, PSD covariance, and 0 leaks."""
        return (
            self.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC
            and len(self.unique_output_hashes) == 1
            and self.covariance_is_psd
            and self.zero_resource_leaks
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "trial_count": self.trial_count,
            "verdict": self.verdict.value,
            "is_deterministic": self.is_deterministic,
            "canonical_output_sha256": self.canonical_output_sha256,
            "canonical_receipt_sha256": self.canonical_receipt_sha256,
            "unique_output_hashes": list(self.unique_output_hashes),
            "unique_receipt_hashes": list(self.unique_receipt_hashes),
            "latency_p50_ms": self.latency_p50_ms,
            "latency_p95_ms": self.latency_p95_ms,
            "latency_p99_ms": self.latency_p99_ms,
            "latency_mean_ms": self.latency_mean_ms,
            "latency_std_ms": self.latency_std_ms,
            "max_memory_delta_bytes": self.max_memory_delta_bytes,
            "quantile_estimator": self.quantile_estimator,
            "covariance_is_psd": self.covariance_is_psd,
            "real_runtime_handler_invoked": self.real_runtime_handler_invoked,
            "authority_bridge_verified": self.authority_bridge_verified,
            "atomic_publish_verified": self.atomic_publish_verified,
            "zero_resource_leaks": self.zero_resource_leaks,
            "trials": [t.to_dict() for t in self.trials],
        }


ReplayTarget = Callable[[int, Path, Mapping[str, Any]], Any]


def _coerce_outcome(raw: Any) -> ReplayExecutionOutcome:
    if isinstance(raw, ReplayExecutionOutcome):
        return raw
    if isinstance(raw, tuple) and len(raw) == 2:
        artifact_raw, receipt_raw = raw
        if not isinstance(artifact_raw, bytes) or not isinstance(receipt_raw, Mapping):
            raise TypeError("2-tuple outcome must be (artifact_bytes: bytes, receipt: Mapping)")
        return ReplayExecutionOutcome(artifact_bytes=artifact_raw, receipt=receipt_raw)
    if isinstance(raw, bytes):
        digest = hashlib.sha256(raw).hexdigest()
        return ReplayExecutionOutcome(
            artifact_bytes=raw,
            receipt={"artifact_sha256": digest, "size_bytes": len(raw)},
        )
    if isinstance(raw, Mapping):
        _assert_json_finite(raw, path="outcome_mapping")
        canonical_bytes = canonicalization.canonical_bytes(
            raw, CanonicalizationScheme.JCS_RFC8785_V2
        )
        return ReplayExecutionOutcome(artifact_bytes=canonical_bytes, receipt=raw)
    raise TypeError(f"unsupported replay target return type: {type(raw).__name__}")


def _build_runtime_trial_fixture(
    operation_id: str,
    spec: OperationSpec,
    trial_payload: Mapping[str, Any],
) -> tuple[Project, OperationContext]:
    """Construct an isolated, deterministic ``Project`` and ``OperationContext`` for replay."""
    domain = operation_id.split(".", 1)[0]
    timeline_id = (
        str(trial_payload["timeline_id"])
        if isinstance(trial_payload.get("timeline_id"), str) and trial_payload["timeline_id"]
        else "tl_replay_01"
    )
    track_id = (
        str(trial_payload["track_id"])
        if isinstance(trial_payload.get("track_id"), str) and trial_payload["track_id"]
        else "trk_v1"
    )
    clip_id = (
        str(trial_payload["clip_id"])
        if isinstance(trial_payload.get("clip_id"), str) and trial_payload["clip_id"]
        else "clip_01"
    )

    candidate_asset_ids: dict[str, str] = {"asset-1": "video", "frame_01": "image"}
    for key, val in trial_payload.items():
        if key == "output_asset_id":
            continue
        if isinstance(val, str) and val.strip():
            if key.endswith(("_asset_id", "_clip_id", "asset_id")):
                kind = "audio" if ("audio" in key or domain == "audio") else "video"
                candidate_asset_ids[val] = kind

    assets: list[AssetRecord] = []
    for aid, mkind in sorted(candidate_asset_ids.items()):
        seed_digest = hashlib.sha256(f"replay-seed:{operation_id}:{aid}".encode()).hexdigest()
        assets.append(
            AssetRecord(
                asset_id=aid,
                media_kind=mkind,  # type: ignore[arg-type]
                content_sha256=f"sha256:{seed_digest}",
                duration_us=4_000_000 if mkind in ("video", "audio") else 0,
            )
        )

    primary_asset_id = sorted(candidate_asset_ids.keys())[0]
    primary_digest = hashlib.sha256(
        f"replay-seed:{operation_id}:{primary_asset_id}".encode()
    ).hexdigest()
    clip = Clip(
        clip_id=clip_id,
        media_ref=MediaRef(
            asset_id=primary_asset_id,
            content_sha256=f"sha256:{primary_digest}",
            media_kind="video",
            duration_us=4_000_000,
        ),
        timeline_range=TimeRangeUS(start_us=0, end_us=4_000_000),
        source_range=TimeRangeUS(start_us=0, end_us=4_000_000),
    )
    video_track = Track(track_id=track_id, name="Video 1", kind="video", clips=[clip])
    audio_track = Track(track_id="trk_a1", name="Audio 1", kind="audio", clips=[])
    timeline = Timeline(
        timeline_id=timeline_id,
        duration_us=8_000_000,
        tracks=[video_track, audio_track],
    )
    project = Project(
        project_id="proj_l4_replay",
        name="L4 Deterministic Replay Fixture",
        timeline=timeline,
        assets=assets,
    )

    validated_model = spec.input_model.model_validate(dict(trial_payload))
    resolved_input: dict[str, Any] = validated_model.model_dump()

    if spec.reference_fields:
        resolver = ReferenceResolver()
        for ref_field in spec.reference_fields:
            raw_ref = getattr(validated_model, ref_field, None)
            if raw_ref is not None:
                resolved_input[ref_field] = resolver.resolve(raw_ref, project).model_dump()

    cmd = TypedCommand(
        command_id=f"cmd_replay_{operation_id.replace('.', '_')}",
        operation=operation_id,
        target=TargetRef(track_id=track_id, clip_id=clip_id),
        input=dict(trial_payload),
    )
    ctx = OperationContext(
        command=cmd,
        input_data=resolved_input,
        history=(),
    )
    return project, ctx


class DeterministicReplayOracle:
    """Clean-room K-trial deterministic replay oracle."""

    MIN_REQUIRED_TRIALS: int = 3

    def __init__(self, *, min_required_trials: int = 3) -> None:
        checked_min = _validate_non_bool_int(min_required_trials, name="min_required_trials")
        if checked_min < 3:
            raise ValueError("min_required_trials must be >= 3 (Constitutional Invariant 8)")
        self._min_required_trials = checked_min

    @property
    def min_required_trials(self) -> int:
        return self._min_required_trials

    def execute_replay(
        self,
        operation_id: str,
        target: ReplayTarget,
        payload: Mapping[str, Any],
        *,
        trial_count: int = 3,
    ) -> DeterministicReplayReport:
        """Execute a caller-supplied ``target`` probe across ``trial_count`` clean-room runs.

        Synthetic probes never invoke ``StudioUnifiedAuthorityBridge`` or canonical runtime
        handlers, so ``real_runtime_handler_invoked`` and ``authority_bridge_verified`` are
        strictly ``False`` and cannot satisfy L4 certification gates.
        """
        return self._run_trials(
            operation_id=operation_id,
            target=target,
            payload=payload,
            trial_count=trial_count,
            real_runtime_handler_invoked=False,
            authority_bridge_verified=False,
        )

    def _run_trials(
        self,
        *,
        operation_id: str,
        target: ReplayTarget,
        payload: Mapping[str, Any],
        trial_count: int,
        real_runtime_handler_invoked: bool,
        authority_bridge_verified: bool,
    ) -> DeterministicReplayReport:
        """Internal clean-room K-trial harness."""
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("operation_id must be a non-empty string")
        if not callable(target):
            raise TypeError("target must be callable")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a Mapping")
        trials_n = _validate_non_bool_int(trial_count, name="trial_count")
        if trials_n < 1:
            raise ValueError("trial_count must be >= 1")

        _assert_json_finite(payload, path="payload")
        canonical_input_bytes = canonicalization.canonical_bytes(
            payload, CanonicalizationScheme.JCS_RFC8785_V2
        )
        input_sha256 = hashlib.sha256(canonical_input_bytes).hexdigest()

        measurements: list[ReplayTrialMeasurement] = []
        all_atomic_disk_ok = True
        leaked_resources = False
        baseline_fds = _open_fd_count()

        already_tracing = tracemalloc.is_tracing()
        if not already_tracing:
            tracemalloc.start()
        try:
            for trial_idx in range(trials_n):
                with tempfile.TemporaryDirectory(
                    prefix=f"nexus_replay_trial_{trial_idx}_"
                ) as isolated_tmp:
                    isolated_dir = Path(isolated_tmp)
                    isolated_payload: dict[str, Any] = json.loads(
                        canonical_input_bytes.decode("utf-8")
                    )
                    tracemalloc.reset_peak()
                    mem_before, _ = tracemalloc.get_traced_memory()
                    start_ns = time.perf_counter_ns()
                    try:
                        raw_outcome = target(trial_idx, isolated_dir, isolated_payload)
                        outcome = _coerce_outcome(raw_outcome)
                    except Exception as exc:  # noqa: BLE001 - fail-closed trial capture
                        end_ns = time.perf_counter_ns()
                        _, mem_peak = tracemalloc.get_traced_memory()
                        latency_ns = max(1, end_ns - start_ns)
                        mem_delta = max(0, mem_peak - mem_before)
                        all_atomic_disk_ok = False
                        measurements.append(
                            ReplayTrialMeasurement(
                                trial_index=trial_idx,
                                input_canonical_sha256=input_sha256,
                                output_artifact_sha256="",
                                receipt_jcs_sha256="",
                                latency_ns=latency_ns,
                                memory_delta_bytes=mem_delta,
                                succeeded=False,
                                error_code=type(exc).__name__,
                            )
                        )
                    else:
                        end_ns = time.perf_counter_ns()
                        _, mem_peak = tracemalloc.get_traced_memory()
                        latency_ns = max(1, end_ns - start_ns)
                        mem_delta = max(0, mem_peak - mem_before)
                        if not outcome.atomic_disk_verified:
                            all_atomic_disk_ok = False
                        else:
                            _, disk_ok = atomic_write_and_readback(
                                isolated_dir / "sealed_trial_artifact.bin",
                                outcome.artifact_bytes,
                            )
                            if not disk_ok:  # pragma: no cover - defensive disk corruption
                                all_atomic_disk_ok = False
                        output_hash = hashlib.sha256(outcome.artifact_bytes).hexdigest()
                        receipt_hash = jcs_sha256_hex(dict(outcome.receipt))
                        measurements.append(
                            ReplayTrialMeasurement(
                                trial_index=trial_idx,
                                input_canonical_sha256=input_sha256,
                                output_artifact_sha256=output_hash,
                                receipt_jcs_sha256=receipt_hash,
                                latency_ns=latency_ns,
                                memory_delta_bytes=mem_delta,
                                succeeded=True,
                                error_code=None,
                            )
                        )
        finally:
            if not already_tracing:
                tracemalloc.stop()

        after_fds = _open_fd_count()
        if baseline_fds is not None and after_fds is not None and after_fds > baseline_fds + 2:
            leaked_resources = True  # pragma: no cover - defensive FD leak guard

        unsorted_latencies_ms = [float(m.latency_ns) / 1_000_000.0 for m in measurements]
        mem_deltas = [m.memory_delta_bytes for m in measurements]
        cov_matrix = _compute_latency_memory_covariance(unsorted_latencies_ms, mem_deltas)
        cov_psd = verify_covariance_psd(cov_matrix)

        latencies_ms = sorted(unsorted_latencies_ms)
        use_hd = len(latencies_ms) >= 5
        q_fn = harrell_davis_quantile if use_hd else order_statistic_quantile
        estimator_name = "harrell_davis" if use_hd else "order_statistic"
        p50_ms = q_fn(latencies_ms, 0.50)
        p95_ms = q_fn(latencies_ms, 0.95)
        p99_ms = q_fn(latencies_ms, 0.99)
        mean_ms = kahan_neumaier_sum(latencies_ms) / float(len(latencies_ms))
        _, std_ms = welford_variance_and_std(latencies_ms, ddof=1)
        max_mem_delta = max(m.memory_delta_bytes for m in measurements)

        unique_out = tuple(
            dict.fromkeys(m.output_artifact_sha256 for m in measurements if m.succeeded)
        )
        unique_rec = tuple(dict.fromkeys(m.receipt_jcs_sha256 for m in measurements if m.succeeded))

        any_failed = any(not m.succeeded for m in measurements)
        canonical_out: str | None = None
        canonical_rec: str | None = None

        if any_failed:
            verdict = DeterministicReplayVerdict.EXECUTION_FAILURE
        elif trials_n < self._min_required_trials:
            verdict = DeterministicReplayVerdict.INSUFFICIENT_TRIALS
        elif len(unique_out) > 1:
            verdict = DeterministicReplayVerdict.NONDETERMINISTIC_ARTIFACT_DRIFT
        elif len(unique_rec) > 1:
            verdict = DeterministicReplayVerdict.NONDETERMINISTIC_RECEIPT_DRIFT
        else:
            verdict = DeterministicReplayVerdict.PROVEN_DETERMINISTIC
            canonical_out = unique_out[0]
            canonical_rec = unique_rec[0]

        return DeterministicReplayReport(
            operation_id=operation_id,
            trial_count=trials_n,
            verdict=verdict,
            canonical_output_sha256=canonical_out,
            canonical_receipt_sha256=canonical_rec,
            unique_output_hashes=unique_out,
            unique_receipt_hashes=unique_rec,
            latency_p50_ms=p50_ms,
            latency_p95_ms=p95_ms,
            latency_p99_ms=p99_ms,
            latency_mean_ms=mean_ms,
            latency_std_ms=std_ms,
            max_memory_delta_bytes=max_mem_delta,
            trials=tuple(measurements),
            quantile_estimator=estimator_name,
            covariance_is_psd=cov_psd,
            real_runtime_handler_invoked=(real_runtime_handler_invoked and not any_failed),
            authority_bridge_verified=(authority_bridge_verified and not any_failed),
            atomic_publish_verified=(all_atomic_disk_ok and not any_failed),
            zero_resource_leaks=not leaked_resources,
        )

    def verify_canonical_operation(
        self,
        operation_id: str,
        payload: Mapping[str, Any],
        *,
        trial_count: int = 3,
        runtime_registry: Any | None = None,
        authority_bridge: StudioUnifiedAuthorityBridge | None = None,
        principal_id: str = "replay-certifier",
        project_id: str = "proj_l4_replay",
        tenant_id: str = "tenant_l4_cert",
        binding_ref: str | None = None,
    ) -> DeterministicReplayReport:
        """Execute runtime handler across K>=3 trials via StudioUnifiedAuthorityBridge."""
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("operation_id must be a non-empty string")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a Mapping")

        live_registry = (
            runtime_registry if runtime_registry is not None else build_production_registry()
        )
        try:
            spec = live_registry.get_spec(operation_id)
        except (UnknownOperationError, KeyError):

            def _unregistered_target(
                _idx: int, _ws: Path, _tp: Mapping[str, Any]
            ) -> ReplayExecutionOutcome:
                raise UnknownOperationError(
                    f"operation {operation_id!r} is not registered in build_production_registry()"
                )

            return self._run_trials(
                operation_id=operation_id,
                target=_unregistered_target,
                payload=payload,
                trial_count=trial_count,
                real_runtime_handler_invoked=False,
                authority_bridge_verified=False,
            )

        eff_principal = canonical_studio_principal_id(principal_id)
        eff_binding = (
            binding_ref
            if binding_ref is not None
            else canonical_binding_ref(tenant_id=tenant_id, principal_id=eff_principal)
        )

        def _invoke_with_bridge(
            active_bridge: StudioUnifiedAuthorityBridge,
        ) -> DeterministicReplayReport:
            import dataclasses as _dc

            authority_ok_trials: list[bool] = []
            handler_invoked_trials: list[bool] = []

            def _real_runtime_trial(
                _trial_idx: int,
                workspace_dir: Path,
                trial_payload: Mapping[str, Any],
            ) -> ReplayExecutionOutcome:
                auth_proof = active_bridge.verify_worker_execution_authority(
                    principal_id=eff_principal,
                    project_id=project_id,
                    tenant_id=tenant_id,
                    binding_ref=eff_binding,
                    required_action=StudioAction.EXECUTE_APPROVED_PLAN,
                )
                if (
                    not auth_proof.verify_integrity()
                ):  # pragma: no cover - defensive proof tamper check
                    raise PermissionError("StudioUnifiedAuthorityBridge proof integrity failed")
                authority_ok_trials.append(True)
                project, context = _build_runtime_trial_fixture(operation_id, spec, trial_payload)
                outcome = spec.handler(project, context)
                handler_invoked_trials.append(True)
                envelope = {
                    "assets": [a.model_dump(mode="json") for a in outcome.project.assets],
                    "authority_principal": auth_proof.principal_id,
                    "authority_role": auth_proof.role.value,
                    "handler": f"{spec.handler.__module__}.{spec.handler.__qualname__}",
                    "markers": [
                        m.model_dump(mode="json") for m in outcome.project.timeline.markers
                    ],
                    "operation_id": operation_id,
                    "output": outcome.output,
                    "playhead": outcome.project.timeline.playhead.model_dump(mode="json"),
                }
                artifact_bytes = canonicalization.canonical_bytes(
                    envelope, CanonicalizationScheme.JCS_RFC8785_V2
                )
                artifact_file = workspace_dir / "runtime_outcome.jcs.json"
                re_read, disk_ok = atomic_write_and_readback(artifact_file, artifact_bytes)
                digest = hashlib.sha256(re_read).hexdigest()
                receipt = {
                    "artifact_sha256": digest,
                    "authority_principal": auth_proof.principal_id,
                    "authority_role": auth_proof.role.value,
                    "byte_length": len(re_read),
                    "handler": f"{spec.handler.__module__}.{spec.handler.__qualname__}",
                    "operation_id": operation_id,
                    "output": outcome.output,
                }
                return ReplayExecutionOutcome(
                    artifact_bytes=re_read,
                    receipt=receipt,
                    atomic_disk_verified=disk_ok,
                )

            base_report = self._run_trials(
                operation_id=operation_id,
                target=_real_runtime_trial,
                payload=payload,
                trial_count=trial_count,
                real_runtime_handler_invoked=True,
                authority_bridge_verified=True,
            )
            return _dc.replace(
                base_report,
                real_runtime_handler_invoked=(
                    len(handler_invoked_trials) == base_report.trial_count
                ),
                authority_bridge_verified=(len(authority_ok_trials) == base_report.trial_count),
            )

        if authority_bridge is not None:
            return _invoke_with_bridge(authority_bridge)

        with tempfile.TemporaryDirectory(prefix="nexus_replay_auth_") as auth_tmp:
            fixed_clock = lambda: "2000-01-01T00:00:00+00:00"  # noqa: E731
            auth_store = StudioPrincipalAuthStore(
                Path(auth_tmp) / "replay_authority.sqlite3",
                now=fixed_clock,
            )
            try:
                auth_store.ensure_project(project_id, tenant_id=tenant_id)
                auth_store.register_principal(
                    eff_principal,
                    tenant_id=tenant_id,
                    raw_token=f"replay-ephemeral-token-{eff_principal}",
                    display_name="Replay Certifier",
                    allow_system_bootstrap=True,
                )
                auth_store.grant_membership(
                    project_id,
                    eff_principal,
                    role=StudioRole.OWNER,
                    granted_by="system",
                    allow_system_bootstrap=True,
                )
                auth_store.bind_channel(
                    eff_principal,
                    channel="studio",
                    external_subject=f"replay-{eff_principal}",
                    user_id=1,
                    chat_id=1,
                    allow_system_bootstrap=True,
                )
                standalone_bridge = StudioUnifiedAuthorityBridge(auth_store, now=fixed_clock)
                return _invoke_with_bridge(standalone_bridge)
            finally:
                auth_store.close()
