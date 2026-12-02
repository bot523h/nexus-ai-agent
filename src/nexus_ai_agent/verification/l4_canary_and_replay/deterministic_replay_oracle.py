"""Deterministic Replay Oracle for L4 Canary & Reproducibility Certification.

Executes registered operations or deterministic callables across ``K >= 3`` isolated,
clean-room execution trials, measuring:
1. Bit-exact output artifact SHA-256 reproducibility;
2. RFC 8785 JCS canonical receipt SHA-256 equivalence;
3. Monotonic nanosecond latency quantiles (order-statistic linear interpolation
   and Harrell-Davis beta-weighted quantile estimation for ``n >= 5``), Kahan-Neumaier
   compensated mean, and Welford one-pass sample standard deviation;
4. Peak heap memory delta bounds via ``tracemalloc``.

Constitutional Invariants enforced:
- Python 3.10+ compatible typing and enums (``class ...(str, Enum)``).
- Explicit-loop Kahan-Neumaier compensated summation (never relying on builtin ``sum``).
- Deep immutability (``@dataclass(frozen=True)``, ``tuple``, ``MappingProxyType``).
- Epistemic honesty (Invariant 8): ``trial_count < 3`` returns ``INSUFFICIENT_TRIALS``
  rather than claiming deterministic proof from 1 or 2 runs.
- Safe process-owned temp directory cleanup via ``tempfile.mkdtemp(prefix=...)``.
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import tempfile
import time
import tracemalloc
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme

__all__ = [
    "DeterministicReplayOracle",
    "DeterministicReplayReport",
    "DeterministicReplayVerdict",
    "ReplayExecutionOutcome",
    "ReplayTrialMeasurement",
    "harrell_davis_quantile",
    "jcs_sha256_hex",
    "kahan_neumaier_sum",
    "order_statistic_quantile",
    "regularized_incomplete_beta",
    "welford_variance_and_std",
]

_SHA256_HEX_CHARS = frozenset("0123456789abcdef")


def _validate_finite_float(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real int or float, got {type(value).__name__}")
    result = float(value)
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
    """Recursively reject NaN/Inf floats inside structured payloads."""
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
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = float(m) * (b - float(m)) * x / ((qam + float(m2)) * (a + float(m2)))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + float(m)) * (qab + float(m)) * x / ((a + float(m2)) * (qap + float(m2)))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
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
    NONDETERMINISTIC_ARTIFACT_DRIFT = "NONDETERMINISTIC_ARTIFACT_DRIFT"
    NONDETERMINISTIC_RECEIPT_DRIFT = "NONDETERMINISTIC_RECEIPT_DRIFT"
    EXECUTION_FAILURE = "EXECUTION_FAILURE"
    INSUFFICIENT_TRIALS = "INSUFFICIENT_TRIALS"


@dataclass(frozen=True)
class ReplayExecutionOutcome:
    """Structured result emitted by an isolated replay callable."""

    artifact_bytes: bytes
    receipt: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.artifact_bytes, bytes):
            raise TypeError("artifact_bytes must be bytes")
        if not isinstance(self.receipt, Mapping):
            raise TypeError("receipt must be a Mapping")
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "trial_count": self.trial_count,
            "verdict": self.verdict.value,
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
        """Execute ``target`` across ``trial_count`` clean-room isolated runs."""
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
        already_tracing = tracemalloc.is_tracing()
        if not already_tracing:
            tracemalloc.start()
        try:
            for trial_idx in range(trials_n):
                isolated_dir = Path(tempfile.mkdtemp(prefix=f"nexus_replay_{trial_idx}_"))
                try:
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
                    shutil.rmtree(isolated_dir, ignore_errors=True)
        finally:
            if not already_tracing:
                tracemalloc.stop()

        latencies_ms = sorted(float(m.latency_ns) / 1_000_000.0 for m in measurements)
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
        )

    def verify_canonical_operation(
        self,
        operation_id: str,
        payload: Mapping[str, Any],
        *,
        trial_count: int = 3,
    ) -> DeterministicReplayReport:
        """Execute a deterministic canonical contract transform for ``operation_id``."""

        def _deterministic_probe(
            _trial_idx: int, workspace_dir: Path, trial_payload: Mapping[str, Any]
        ) -> ReplayExecutionOutcome:
            envelope = {
                "operation_id": operation_id,
                "payload": dict(trial_payload),
                "schema": "nexus.l4.deterministic_probe.v1",
            }
            artifact_bytes = canonicalization.canonical_bytes(
                envelope, CanonicalizationScheme.JCS_RFC8785_V2
            )
            artifact_file = workspace_dir / "artifact.jcs.json"
            artifact_file.write_bytes(artifact_bytes)
            re_read = artifact_file.read_bytes()
            digest = hashlib.sha256(re_read).hexdigest()
            receipt = {
                "artifact_sha256": digest,
                "byte_length": len(re_read),
                "operation_id": operation_id,
            }
            return ReplayExecutionOutcome(artifact_bytes=re_read, receipt=receipt)

        return self.execute_replay(
            operation_id=operation_id,
            target=_deterministic_probe,
            payload=payload,
            trial_count=trial_count,
        )
