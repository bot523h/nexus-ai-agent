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
from nexus_ai_agent.nagar.l4_proof_engine import verify_covariance_psd
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme

__all__ = [
    "DeterministicReplayOracle",
    "DeterministicReplayReport",
    "DeterministicReplayVerdict",
    "ReplayExecutionOutcome",
    "ReplayTrialMeasurement",
    "ReplayVerdict",
    "atomic_write_and_readback",
    "harrell_davis_quantile",
    "jcs_sha256_hex",
    "kahan_neumaier_sum",
    "order_statistic_quantile",
    "regularized_incomplete_beta",
    "welford_variance_and_std",
]

_SHA256_HEX_CHARS = frozenset("0123456789abcdef")
_PROC_FD_DIR = Path("/proc/self/fd")


def _open_fd_count() -> int | None:
    try:
        return len(os.listdir(_PROC_FD_DIR))
    except OSError:  # pragma: no cover - non-Linux platforms without /proc/self/fd
        return None


def atomic_write_and_readback(target_path: Path, data: bytes) -> tuple[bytes, bool]:
    """Write ``data`` via temp -> fsync -> os.replace -> dir fsync and verify read-back."""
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
                dir_fd = os.open(str(parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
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
            (x - mean_lat) * (y - mean_mem)
            for x, y in zip(latencies_ms, mem_kb, strict=True)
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
        real_runtime_handler_invoked: bool = False,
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
        all_atomic_disk_ok = True
        leaked_resources = False
        baseline_fds = _open_fd_count()

        already_tracing = tracemalloc.is_tracing()
        if not already_tracing:
            tracemalloc.start()
        try:
            for trial_idx in range(trials_n):
                isolated_dir = Path(tempfile.mkdtemp(prefix=f"nexus_replay_trial_{trial_idx}_"))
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
                            # Persist sealed trial artifact via atomic temp->fsync->replace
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
                    shutil.rmtree(isolated_dir, ignore_errors=True)
                    if isolated_dir.exists():  # pragma: no cover - defensive leak guard
                        leaked_resources = True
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
    ) -> DeterministicReplayReport:
        """Execute the real registered runtime handler for ``operation_id`` across K trials."""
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
                    f"operation {operation_id!r} is not registered in build_runtime_registry()"
                )

            return self.execute_replay(
                operation_id=operation_id,
                target=_unregistered_target,
                payload=payload,
                trial_count=trial_count,
                real_runtime_handler_invoked=False,
            )

        def _real_runtime_trial(
            _trial_idx: int,
            workspace_dir: Path,
            trial_payload: Mapping[str, Any],
        ) -> ReplayExecutionOutcome:
            project, context = _build_runtime_trial_fixture(operation_id, spec, trial_payload)
            outcome = spec.handler(project, context)
            envelope = {
                "assets": [a.model_dump(mode="json") for a in outcome.project.assets],
                "handler": f"{spec.handler.__module__}.{spec.handler.__qualname__}",
                "markers": [m.model_dump(mode="json") for m in outcome.project.timeline.markers],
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

        return self.execute_replay(
            operation_id=operation_id,
            target=_real_runtime_trial,
            payload=payload,
            trial_count=trial_count,
            real_runtime_handler_invoked=True,
        )
