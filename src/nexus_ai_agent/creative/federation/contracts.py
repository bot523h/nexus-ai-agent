"""NEF — the NAGAR Engine Federation contract layer.

Deeply immutable value objects shared by every engine adapter, the DAG
compiler, the master verifier and the golden pipelines:

* exact rational media time over Q (never ``float``) with an audio-sample lock;
* colorimetric compatibility and coordinate-transform witnesses whose Gramian
  spectral condition number is computed from exact eigenvalues;
* deterministic execution identity (RFC 8785 JCS inside a domain separator);
* the engine manifest / request / result envelope, where a result is
  structurally forbidden from claiming :attr:`EngineOutputClass.VERIFIED_ARTIFACT`
  — only the master verifier can promote an artifact;
* the media codecs the platform reads and writes for real (8-bit RGB PNG and
  16-bit PCM WAV), and the RFC 6962 Merkle helper used for provenance.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import stat
import struct
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Protocol, runtime_checkable

#: Domain separator prefixed to every deterministic execution key (Invariant 4).
NEF_DOMAIN_PREFIX = b"NEF\x00"

#: The ABI the shipped engine drivers implement; a manifest declaring another ABI
#: can never be preflighted as ready.
ENGINE_ABI_VERSION = "nef-abi-1"

SUPPORTED_AUDIO_SAMPLE_RATES = frozenset({16000, 22050, 44100, 48000, 96000})
SUPPORTED_BIT_DEPTHS = frozenset({8, 10, 12, 16, 32})

#: Smallest Gramian eigenvalue treated as non-singular.
SINGULAR_EIGENVALUE_FLOOR = 1e-15

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_WAV_RIFF = b"RIFF"
_WAV_WAVE = b"WAVE"
_SHA256_PREFIX = "sha256:"


# --------------------------------------------------------------------------- #
# Enumerations
# --------------------------------------------------------------------------- #


class EngineFamily(str, Enum):
    """Coarse capability family an engine belongs to."""

    DIRECTOR_PLANNING = "DIRECTOR_PLANNING"
    PHYSICAL_VISUAL = "PHYSICAL_VISUAL"
    TEMPORAL_CONTINUITY = "TEMPORAL_CONTINUITY"
    AUDIO_ACOUSTICS = "AUDIO_ACOUSTICS"
    VERIFICATION_TRUST = "VERIFICATION_TRUST"
    OPERATIONAL_PACK = "OPERATIONAL_PACK"


class EngineOutputClass(str, Enum):
    """How much authority an output carries."""

    PROPOSAL = "PROPOSAL"
    PREVIEW = "PREVIEW"
    EXECUTION = "EXECUTION"
    VERIFIED_ARTIFACT = "VERIFIED_ARTIFACT"


class VerificationEpistemicState(str, Enum):
    """Five-state epistemic verdict shared by every verifier and the court."""

    PASS = "PASS"
    PARTIAL = "PARTIAL"
    VIOLATED = "VIOLATED"
    UNOBSERVED = "UNOBSERVED"
    BLOCKED = "BLOCKED"


class CoordinateSpace(str, Enum):
    """Space a transform matrix maps from and to."""

    WORLD_SPACE = "WORLD_SPACE"
    CAMERA_SPACE = "CAMERA_SPACE"
    NDC_SPACE = "NDC_SPACE"
    SCREEN_SPACE = "SCREEN_SPACE"
    PIXEL_SPACE = "PIXEL_SPACE"


class ColorPrimaries(str, Enum):
    """Chromaticity primaries an artifact is authored in."""

    BT709 = "BT709"
    BT2020 = "BT2020"
    DCI_P3 = "DCI_P3"
    ACES_AP0 = "ACES_AP0"
    ACES_AP1 = "ACES_AP1"


class TransferFunction(str, Enum):
    """Opto-electronic transfer function of an artifact."""

    LINEAR = "LINEAR"
    SRGB = "SRGB"
    BT1886 = "BT1886"
    PQ_ST2084 = "PQ_ST2084"
    HLG_ARIB_B67 = "HLG_ARIB_B67"


class DynamicRangeMode(str, Enum):
    """Dynamic range an artifact was graded in."""

    SDR = "SDR"
    HDR10 = "HDR10"
    ACES_SCENE_LINEAR = "ACES_SCENE_LINEAR"


class DeterminismTier(str, Enum):
    """How reproducible an engine's bytes are."""

    BIT_EXACT = "BIT_EXACT"
    NUMERICAL_BOUNDED = "NUMERICAL_BOUNDED"
    SEEDED_STOCHASTIC = "SEEDED_STOCHASTIC"


class ExecutionStatus(str, Enum):
    """Terminal (or blocked) status of one engine execution."""

    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    BLOCKED = "BLOCKED"


# --------------------------------------------------------------------------- #
# Numeric hygiene
# --------------------------------------------------------------------------- #


def require_int(value: object, name: str, *, minimum: int | None = None) -> int:
    """Type-strict integer check (``bool`` is refused, not coerced)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def require_float(value: object, name: str, *, minimum: float | None = None) -> float:
    """Finite real check with an optional lower bound."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number, not {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {result!r}")
    if minimum is not None and result < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {result!r}")
    return result


def require_unit_interval(value: object, name: str) -> float:
    """Finite real in ``[0.0, 1.0]``."""
    result = require_float(value, name, minimum=0.0)
    if result > 1.0:
        raise ValueError(f"{name} must be <= 1.0, got {result!r}")
    return result


def require_exact_fraction(value: object, name: str) -> Fraction:
    """Coerce ``value`` to an exact :class:`Fraction`, refusing ``float``/``bool``."""
    if isinstance(value, bool) or not isinstance(value, (int, Fraction)):
        raise TypeError(
            f"{name} must be an int or Fraction (exact media time, Invariant 2), "
            f"not {type(value).__name__}"
        )
    return Fraction(value)


def require_str(value: object, name: str) -> str:
    """Non-empty string check."""
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, not {type(value).__name__}")
    if not value:
        raise ValueError(f"{name} must be non-empty")
    return value


def require_enum(value: object, enum_type: type[Enum], name: str) -> None:
    """Exact enum membership check (no string coercion)."""
    if not isinstance(value, enum_type):
        raise TypeError(f"{name} must be a valid {enum_type.__name__}, not {type(value).__name__}")


def require_bool(value: object, name: str) -> bool:
    """Strict boolean check."""
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool, not {type(value).__name__}")
    return value


def neumaier_sum(values: Iterable[float]) -> float:
    """Kahan–Neumaier compensated summation (Invariant 3).

    ``+ 0.0`` normalises a ``-0.0`` result so digests never depend on the sign of
    zero that IEEE arithmetic happens to produce.
    """
    total = 0.0
    compensation = 0.0
    for value in values:
        updated = total + value
        if abs(total) >= abs(value):
            compensation += (total - updated) + value
        else:
            compensation += (value - updated) + total
        total = updated
    return total + compensation + 0.0


def symmetric_eigenvalues(matrix: Sequence[Sequence[float]]) -> tuple[float, ...]:
    """Ascending eigenvalues of a real symmetric matrix (cyclic Jacobi).

    Deterministic: fixed sweep order, fixed rotation sign, absolute
    off-diagonal tolerance. ``n <= 2`` has a closed form, so no sweep runs.
    """
    n = len(matrix)
    if n == 0:
        raise ValueError("eigenvalues of an empty matrix are undefined")
    if n == 1:
        return (require_float(matrix[0][0], "matrix[0][0]"),)
    if n == 2:
        a, b = matrix[0][0], matrix[0][1]
        c, d = matrix[1][0], matrix[1][1]
        trace = a + d
        disc = math.sqrt(max(0.0, (a - d) ** 2 + 4.0 * b * c))
        return ((trace - disc) / 2.0, (trace + disc) / 2.0)

    work = [[require_float(value, "matrix element") for value in row] for row in matrix]
    for _sweep in range(100):  # pragma: no branch - converges long before the cap
        off_diagonal = neumaier_sum(
            work[i][j] * work[i][j] for i in range(n) for j in range(n) if i != j
        )
        if off_diagonal <= 1e-30:
            break
        for p in range(n - 1):
            for q in range(p + 1, n):
                apq = work[p][q]
                if abs(apq) <= 1e-300:
                    continue
                app, aqq = work[p][p], work[q][q]
                theta = (aqq - app) / (2.0 * apq)
                t = math.copysign(1.0, theta) / (abs(theta) + math.sqrt(theta * theta + 1.0))
                c = 1.0 / math.sqrt(t * t + 1.0)
                s = t * c
                for k in range(n):
                    if k == p or k == q:
                        continue
                    akp, akq = work[k][p], work[k][q]
                    work[k][p] = work[p][k] = c * akp - s * akq
                    work[k][q] = work[q][k] = s * akp + c * akq
                work[p][p] = c * c * app - 2.0 * s * c * apq + s * s * aqq
                work[q][q] = s * s * app + 2.0 * s * c * apq + c * c * aqq
                work[p][q] = work[q][p] = 0.0
    return tuple(sorted(work[i][i] for i in range(n)))


def symmetric_eigenvectors(
    matrix: Sequence[Sequence[float]],
) -> tuple[tuple[float, ...], tuple[tuple[float, ...], ...]]:
    """Ascending eigenvalues and their orthonormal eigenvectors (columns)."""
    n = len(matrix)
    if n == 0:
        raise ValueError("eigendecomposition of an empty matrix is undefined")
    if any(len(row) != n for row in matrix):
        raise ValueError("eigendecomposition requires a square matrix")
    if n == 1:
        return (require_float(matrix[0][0], "matrix[0][0]"),), ((1.0,),)
    work = [[require_float(value, "matrix element") for value in row] for row in matrix]
    vectors = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    for _sweep in range(100):  # pragma: no branch - converges long before the cap
        off_diagonal = neumaier_sum(
            work[i][j] * work[i][j] for i in range(n) for j in range(n) if i != j
        )
        if off_diagonal <= 1e-30:
            break
        for p in range(n - 1):
            for q in range(p + 1, n):
                apq = work[p][q]
                if abs(apq) <= 1e-300:
                    continue
                app, aqq = work[p][p], work[q][q]
                theta = (aqq - app) / (2.0 * apq)
                t = math.copysign(1.0, theta) / (abs(theta) + math.sqrt(theta * theta + 1.0))
                c = 1.0 / math.sqrt(t * t + 1.0)
                s = t * c
                for k in range(n):
                    if k == p or k == q:
                        continue
                    akp, akq = work[k][p], work[k][q]
                    work[k][p] = work[p][k] = c * akp - s * akq
                    work[k][q] = work[q][k] = s * akp + c * akq
                work[p][p] = c * c * app - 2.0 * s * c * apq + s * s * aqq
                work[q][q] = s * s * app + 2.0 * s * c * apq + c * c * aqq
                work[p][q] = work[q][p] = 0.0
                for k in range(n):
                    vkp, vkq = vectors[k][p], vectors[k][q]
                    vectors[k][p] = c * vkp - s * vkq
                    vectors[k][q] = s * vkp + c * vkq
    order = sorted(range(n), key=lambda index: work[index][index])
    values = tuple(work[index][index] for index in order)
    columns = tuple(tuple(vectors[row][index] for row in range(n)) for index in order)
    return values, columns


def jsonable_value(value: object) -> object:
    """Project a value tree onto exact JSON types (``Fraction`` becomes ``"n/d"``)."""
    if value is None or isinstance(value, (bool, str, int, float)):
        return value
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    if isinstance(value, Mapping):
        return {str(key): jsonable_value(item) for key, item in sorted(value.items(), key=str)}
    if isinstance(value, (list, tuple)):
        return [jsonable_value(item) for item in value]
    raise TypeError(f"value of type {type(value).__name__} is not projectable to JSON")


def validate_psd_matrix(
    matrix: Sequence[Sequence[float]], *, tolerance: float = 1e-12
) -> tuple[float, ...]:
    """Full positive-semi-definiteness proof of ``Sigma >= 0`` (Invariant 3).

    Four independent necessary conditions, then the exact spectrum: symmetry,
    non-negative diagonal, Cauchy–Schwarz ``|C_ij|^2 <= C_ii C_jj``, and Jacobi
    eigenvalues with ``lambda_min >= -tolerance`` from ``n >= 3``. Returns the
    ascending spectrum so callers can reuse it.
    """
    rows = len(matrix)
    if rows == 0:
        raise ValueError("covariance matrix must be non-empty")
    if any(len(row) != rows for row in matrix):
        raise ValueError("covariance matrix must be square")
    checked = [[require_float(value, "covariance element") for value in row] for row in matrix]
    for i in range(rows):
        for j in range(rows):
            if checked[i][j] != checked[j][i]:
                raise ValueError(f"covariance matrix is not symmetric at ({i},{j})")
    for i in range(rows):
        if checked[i][i] < 0.0:
            raise ValueError(f"covariance diagonal is negative at ({i},{i})")
    for i in range(rows):
        for j in range(rows):
            lhs = checked[i][j] * checked[i][j]
            rhs = checked[i][i] * checked[j][j]
            if lhs > rhs + tolerance * max(1.0, rhs):
                raise ValueError(f"covariance violates Cauchy-Schwarz at ({i},{j})")
    if rows >= 3:
        spectrum = symmetric_eigenvalues(checked)
        if spectrum[0] < -tolerance:
            raise ValueError(f"covariance has a negative eigenvalue {spectrum[0]!r}")
        return spectrum
    return tuple(sorted(checked[i][i] for i in range(rows)))


# --------------------------------------------------------------------------- #
# Exact rational media time
# --------------------------------------------------------------------------- #


def fraction_to_text(value: Fraction) -> str:
    """Exact rational as ``"num/den"`` — the only JCS-safe spelling of a rational."""
    exact = require_exact_fraction(value, "value")
    return f"{exact.numerator}/{exact.denominator}"


def fraction_from_text(text: str) -> Fraction:
    """Parse ``"num/den"`` (or ``"num"``) back into an exact rational."""
    if not isinstance(text, str) or not text:
        raise ValueError("rational text must be a non-empty string")
    numerator, _, denominator = text.partition("/")
    return Fraction(int(numerator), int(denominator) if denominator else 1)


@dataclass(frozen=True)
class RationalMediaTimebase:
    """Frame rate and audio sample rate as exact rationals (Invariant 2)."""

    frame_rate_num: int
    frame_rate_den: int = 1
    audio_sample_rate_hz: int = 48000
    vfr_pts_seconds: tuple[Fraction, ...] = ()

    def __post_init__(self) -> None:
        require_int(self.frame_rate_num, "frame_rate_num", minimum=1)
        require_int(self.frame_rate_den, "frame_rate_den", minimum=1)
        require_int(self.audio_sample_rate_hz, "audio_sample_rate_hz", minimum=1)
        if self.audio_sample_rate_hz not in SUPPORTED_AUDIO_SAMPLE_RATES:
            raise ValueError(
                f"audio_sample_rate_hz must be one of {sorted(SUPPORTED_AUDIO_SAMPLE_RATES)}, "
                f"got {self.audio_sample_rate_hz}"
            )
        if not isinstance(self.vfr_pts_seconds, tuple):
            raise TypeError(
                f"vfr_pts_seconds must be a tuple of Fractions, not "
                f"{type(self.vfr_pts_seconds).__name__}"
            )
        previous: Fraction | None = None
        for index, point in enumerate(self.vfr_pts_seconds):
            exact = require_exact_fraction(point, f"vfr_pts_seconds[{index}]")
            if exact < 0:
                raise ValueError(f"vfr_pts_seconds[{index}] must be >= 0, got {exact}")
            if previous is not None and exact <= previous:
                raise ValueError(
                    "vfr_pts_seconds must be strictly increasing: "
                    f"index {index - 1} -> {index} is {previous} -> {exact}"
                )
            previous = exact

    @property
    def frame_rate(self) -> Fraction:
        """The exact frame rate as a reduced rational."""
        return Fraction(self.frame_rate_num, self.frame_rate_den)

    def frame_index_to_seconds(self, frame_index: int) -> Fraction:
        """Timestamp of ``frame_index``; honours VFR timestamps when present."""
        require_int(frame_index, "frame_index", minimum=0)
        if self.vfr_pts_seconds:
            if frame_index >= len(self.vfr_pts_seconds):
                raise ValueError(
                    f"frame_index {frame_index} is outside the VFR table "
                    f"(0..{len(self.vfr_pts_seconds) - 1})"
                )
            return self.vfr_pts_seconds[frame_index]
        return Fraction(frame_index, 1) / self.frame_rate

    def exact_audio_sample_count(self, duration_seconds: Fraction) -> int:
        """``N = f_s * T`` — refusing sub-sample fractional drift."""
        exact = require_exact_fraction(duration_seconds, "duration_seconds")
        if exact < 0:
            raise ValueError(f"duration_seconds must be >= 0, got {exact}")
        count = exact * self.audio_sample_rate_hz
        if count.denominator != 1:
            raise ValueError(
                f"duration {exact} at {self.audio_sample_rate_hz} Hz is not an exact whole "
                f"number of samples (fractional part {count - int(count)})"
            )
        return int(count)

    def to_jcs_dict(self) -> dict[str, object]:
        """Canonical JSON projection for digests."""
        return {
            "frame_rate": fraction_to_text(self.frame_rate),
            "audio_sample_rate_hz": self.audio_sample_rate_hz,
            "vfr_pts_seconds": [fraction_to_text(point) for point in self.vfr_pts_seconds],
        }


# --------------------------------------------------------------------------- #
# Colorimetry and coordinate transforms
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ColorimetricProfile:
    """Primaries + transfer function + dynamic range an artifact is authored in."""

    primaries: ColorPrimaries = ColorPrimaries.BT709
    transfer: TransferFunction = TransferFunction.SRGB
    dynamic_range: DynamicRangeMode = DynamicRangeMode.SDR
    bit_depth: int = 8
    white_point: str = "D65"

    def __post_init__(self) -> None:
        require_enum(self.primaries, ColorPrimaries, "primaries")
        require_enum(self.transfer, TransferFunction, "transfer")
        require_enum(self.dynamic_range, DynamicRangeMode, "dynamic_range")
        require_int(self.bit_depth, "bit_depth")
        if self.bit_depth not in SUPPORTED_BIT_DEPTHS:
            raise ValueError(
                f"bit_depth must be one of {sorted(SUPPORTED_BIT_DEPTHS)}, got {self.bit_depth}"
            )
        require_str(self.white_point, "white_point")

    def is_compatible_with(
        self, other: ColorimetricProfile, *, allow_explicit_tone_map: bool = False
    ) -> bool:
        """Whether an edge may hand this profile to ``other`` without corruption.

        Identical profiles are always compatible. A dynamic-range crossing
        (HDR10 / ACES scene-linear <-> SDR) requires an explicit tone map, and a
        primaries or transfer change requires an explicit transform node; only
        the caller can authorise either, via ``allow_explicit_tone_map``.
        """
        if not isinstance(other, ColorimetricProfile):
            raise TypeError(f"other must be a ColorimetricProfile, not {type(other).__name__}")
        if (
            self.primaries is other.primaries
            and self.transfer is other.transfer
            and self.dynamic_range is other.dynamic_range
        ):
            return True
        crossing_dynamic_range = (self.dynamic_range is DynamicRangeMode.SDR) != (
            other.dynamic_range is DynamicRangeMode.SDR
        )
        if crossing_dynamic_range and not allow_explicit_tone_map:
            return False
        return allow_explicit_tone_map

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "primaries": self.primaries.value,
            "transfer": self.transfer.value,
            "dynamic_range": self.dynamic_range.value,
            "bit_depth": self.bit_depth,
            "white_point": self.white_point,
        }


@dataclass(frozen=True)
class CoordinateTransformWitness:
    """A 3x3/4x4 transform plus the spectral condition number it must satisfy."""

    source_space: CoordinateSpace
    target_space: CoordinateSpace
    matrix_rows: tuple[tuple[float, ...], ...]
    max_condition_number: float = 1e6

    def __post_init__(self) -> None:
        require_enum(self.source_space, CoordinateSpace, "source_space")
        require_enum(self.target_space, CoordinateSpace, "target_space")
        dimensions = len(self.matrix_rows)
        if dimensions not in (3, 4):
            raise ValueError(f"matrix_rows must be 3x3 or 4x4, got {dimensions}x?")
        checked: list[tuple[float, ...]] = []
        for index, row in enumerate(self.matrix_rows):
            if len(row) != dimensions:
                raise ValueError(
                    f"matrix_rows[{index}] must have {dimensions} entries, got {len(row)}"
                )
            checked.append(
                tuple(require_float(value, f"matrix_rows[{index}] element") for value in row)
            )
        object.__setattr__(self, "matrix_rows", tuple(checked))
        require_float(self.max_condition_number, "max_condition_number", minimum=1.0)

    def gramian_condition_number(self) -> float:
        """``kappa_2(G) = lambda_max(G) / lambda_min(G)`` for ``G = M^T M``."""
        dimensions = len(self.matrix_rows)
        gramian: list[list[float]] = []
        for i in range(dimensions):
            row: list[float] = []
            for j in range(dimensions):
                row.append(
                    neumaier_sum(
                        self.matrix_rows[k][i] * self.matrix_rows[k][j] for k in range(dimensions)
                    )
                )
            gramian.append(row)
        spectrum = symmetric_eigenvalues(gramian)
        smallest = spectrum[0]
        largest = spectrum[-1]
        if smallest <= SINGULAR_EIGENVALUE_FLOOR:
            raise ValueError(f"transform Gramian is singular (lambda_min={smallest!r})")
        condition = largest / smallest
        if condition > self.max_condition_number:
            raise ValueError(
                f"transform Gramian condition number {condition!r} exceeds "
                f"{self.max_condition_number!r}: the witness is numerically unusable"
            )
        return condition

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "source_space": self.source_space.value,
            "target_space": self.target_space.value,
            "matrix_rows": [list(row) for row in self.matrix_rows],
            "max_condition_number": self.max_condition_number,
        }


# --------------------------------------------------------------------------- #
# Digests, paths and cryptographic hygiene
# --------------------------------------------------------------------------- #


def sha256_hex(data: bytes) -> str:
    """Hex SHA-256 of ``data`` (no prefix); the platform-wide digest spelling."""
    return hashlib.sha256(data).hexdigest()


def jcs_bytes(payload: object) -> bytes:
    """RFC 8785 bytes through the versioned provenance surface.

    The federation never touches ``provenance.jcs`` directly: the legacy and JCS
    spellings differ, and ``provenance.canonicalization`` is the sanctioned,
    version-tagged bridge that ``tests/architecture/test_jcs_legacy_isolation.py``
    recognises.
    """
    from nexus_ai_agent.provenance import canonicalization

    return canonicalization.canonical_bytes(
        payload, canonicalization.CanonicalizationScheme.JCS_RFC8785_V2
    )


def canonical_digest(value: object) -> str:
    """``sha256:<hex>`` over the RFC 8785 canonical bytes of ``value``."""
    return _SHA256_PREFIX + sha256_hex(jcs_bytes(value))


def hmac_sha256_hex(key: bytes, message: bytes) -> str:
    """Hex HMAC-SHA256; comparisons must always go through :func:`digest_matches`."""
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def digest_matches(left: str, right: str) -> bool:
    """Constant-time digest comparison (Invariant 6)."""
    if not isinstance(left, str) or not isinstance(right, str):
        raise TypeError("digest comparisons require two str values")
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def authorize_regular_file(
    path: str | os.PathLike[str], authorized_root: str | os.PathLike[str]
) -> Path:
    """Resolve ``path`` under ``authorized_root``, rejecting symlinks and specials.

    ``lstat`` sees the link itself (so a symlink is refused rather than followed),
    and ``resolve(strict=True)`` must land back inside the resolved root, which
    defeats ``..`` traversal and symlinked parents alike.
    """
    root = Path(authorized_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"authorized_root is not a directory: {root}")
    candidate = Path(path)
    info = os.lstat(candidate)
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"refusing symlink: {candidate}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"refusing non-regular file: {candidate}")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError(f"path escapes the authorized root: {resolved} is outside {root}")
    return resolved


def read_authorized_bytes(
    path: str | os.PathLike[str], authorized_root: str | os.PathLike[str]
) -> bytes:
    """Read a verified regular file with ``O_NOFOLLOW`` after the path proof."""
    resolved = authorize_regular_file(path, authorized_root)
    return read_regular_file(resolved)


def read_regular_file(path: Path) -> bytes:
    """``O_NOFOLLOW`` read of an already-resolved regular file."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"file changed type after authorisation: {path}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(descriptor)
    return b"".join(chunks)


def atomic_write_authorized_bytes(data: bytes, path: str, authorized_root: str) -> tuple[str, int]:
    """Write ``data`` with ``O_NOFOLLOW|O_CREAT|O_TRUNC``, fsync, and return digest+size."""
    root = Path(authorized_root).resolve(strict=True)
    target = Path(path)
    if target.exists() or target.is_symlink():
        raise ValueError(f"refusing to overwrite an existing path: {target}")
    parent = target.parent.resolve(strict=True)
    if not parent.is_relative_to(root):
        raise ValueError(f"staging target escapes the authorized staging root: {target}")
    descriptor = os.open(
        target,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
        0o600,
    )
    try:
        written = 0
        while written < len(data):
            written += os.write(descriptor, data[written:])
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return sha256_hex(data), len(data)


def rfc6962_merkle_root(leaves: Sequence[bytes]) -> str:
    """RFC 6962 domain-separated Merkle root (``0x00`` leaf, ``0x01`` interior)."""
    if not leaves:
        raise ValueError("a Merkle tree needs at least one leaf")
    level = [hashlib.sha256(b"\x00" + leaf).digest() for leaf in leaves]
    while len(level) > 1:
        merged: list[bytes] = []
        for index in range(0, len(level) - 1, 2):
            merged.append(hashlib.sha256(b"\x01" + level[index] + level[index + 1]).digest())
        if len(level) % 2 == 1:
            merged.append(level[-1])
        level = merged
    return level[0].hex()


# --------------------------------------------------------------------------- #
# Media codecs (real PNG and PCM WAV, written and read without third parties)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PngImage:
    """A decoded 8-bit image: ``rows`` holds raw sample bytes per scanline."""

    width: int
    height: int
    color_type: int
    bit_depth: int
    rows: tuple[bytes, ...]

    @property
    def channels(self) -> int:
        return {0: 1, 2: 3}[self.color_type]

    def rgb_rows(self) -> tuple[bytes, ...]:
        if self.color_type != 2:
            raise ValueError(f"image is not RGB (color_type={self.color_type})")
        return self.rows


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def encode_rgb_png(width: int, height: int, rows: Sequence[bytes]) -> bytes:
    """Encode 8-bit RGB scanlines as a PNG with per-chunk CRC32 (filter 0)."""
    require_int(width, "width", minimum=1)
    require_int(height, "height", minimum=1)
    if len(rows) != height:
        raise ValueError(f"expected {height} rows, got {len(rows)}")
    payload = bytearray()
    for index, row in enumerate(rows):
        if len(row) != width * 3:
            raise ValueError(f"row {index} must be {width * 3} bytes, got {len(row)}")
        payload.append(0)
        payload.extend(row)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(bytes(payload), 9))
        + _png_chunk(b"IEND", b"")
    )


def _paeth(left: int, above: int, upper_left: int) -> int:
    estimate = left + above - upper_left
    distance_left = abs(estimate - left)
    distance_above = abs(estimate - above)
    distance_upper_left = abs(estimate - upper_left)
    if distance_left <= distance_above and distance_left <= distance_upper_left:
        return left
    if distance_above <= distance_upper_left:
        return above
    return upper_left


def _unfilter(filter_type: int, line: bytearray, previous: bytes, bpp: int) -> bytearray:
    if filter_type == 0:
        return line
    for index in range(len(line)):
        left = line[index - bpp] if index >= bpp else 0
        above = previous[index]
        upper_left = previous[index - bpp] if index >= bpp else 0
        if filter_type == 1:
            predictor = left
        elif filter_type == 2:
            predictor = above
        elif filter_type == 3:
            predictor = (left + above) // 2
        elif filter_type == 4:
            predictor = _paeth(left, above, upper_left)
        else:
            raise ValueError(f"unknown PNG filter type {filter_type}")
        line[index] = (line[index] + predictor) & 0xFF
    return line


def decode_rgb_png(data: bytes) -> PngImage:
    """Decode and integrity-check a non-interlaced 8-bit PNG (any filter type)."""
    if not data.startswith(_PNG_SIGNATURE):
        raise ValueError("invalid PNG signature")
    offset = len(_PNG_SIGNATURE)
    header: tuple[int, int, int, int, int, int, int] | None = None
    compressed = bytearray()
    saw_end = False
    while offset < len(data):
        if offset + 8 > len(data):
            raise ValueError("truncated PNG chunk header")
        (length,) = struct.unpack(">I", data[offset : offset + 4])
        tag = data[offset + 4 : offset + 8]
        body = data[offset + 8 : offset + 8 + length]
        if len(body) != length:
            raise ValueError(f"truncated PNG chunk {tag!r}")
        if offset + 12 + length > len(data):
            raise ValueError(f"truncated PNG chunk {tag!r} CRC")
        (expected_crc,) = struct.unpack(">I", data[offset + 8 + length : offset + 12 + length])
        if zlib.crc32(tag + body) & 0xFFFFFFFF != expected_crc:
            raise ValueError(f"PNG chunk {tag!r} fails its CRC32 check")
        offset += 12 + length
        if tag == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
            if header[6] != 0:
                raise ValueError("interlaced PNG is not supported")
        elif tag == b"IDAT":
            compressed.extend(body)
        elif tag == b"IEND":
            saw_end = True
            break
    if header is None:
        raise ValueError("PNG has no IHDR chunk")
    if not saw_end:
        raise ValueError("PNG has no IEND chunk")
    width, height, bit_depth, color_type, _compression, _filter, _interlace = header
    if bit_depth != 8:
        raise ValueError(f"only 8-bit PNGs are supported, got {bit_depth}")
    channels = {0: 1, 2: 3}.get(color_type)
    if channels is None:
        raise ValueError(f"unsupported PNG color type {color_type}")
    raw = zlib.decompress(bytes(compressed))
    stride = width * channels
    if len(raw) != height * (stride + 1):
        raise ValueError(f"PNG payload is {len(raw)} bytes, expected {height * (stride + 1)}")
    rows: list[bytes] = []
    previous = bytes(stride)
    for row_index in range(height):
        start = row_index * (stride + 1)
        filter_type = raw[start]
        line = bytearray(raw[start + 1 : start + 1 + stride])
        line = _unfilter(filter_type, line, previous, channels)
        rows.append(bytes(line))
        previous = rows[-1]
    return PngImage(
        width=width,
        height=height,
        color_type=color_type,
        bit_depth=bit_depth,
        rows=tuple(rows),
    )


@dataclass(frozen=True)
class WavPcm:
    """A decoded 16-bit PCM WAV file."""

    sample_rate: int
    channels: int
    sample_width: int
    frame_count: int
    frames: bytes

    @property
    def sample_count(self) -> int:
        """Total interleaved sample count (``frames * channels``)."""
        return self.frame_count * self.channels

    def channel_samples(self, channel: int) -> tuple[int, ...]:
        """Signed 16-bit samples of one channel, in frame order."""
        if not 0 <= channel < self.channels:
            raise ValueError(f"channel {channel} is outside 0..{self.channels - 1}")
        values = struct.unpack(f"<{self.frame_count * self.channels}h", self.frames)
        return values[channel :: self.channels]

    def duration_seconds(self) -> Fraction:
        """Exact duration in Q."""
        return Fraction(self.frame_count, self.sample_rate)


def parse_wav_header(data: bytes) -> tuple[int, int, int, int]:
    """Independent RIFF/WAVE header check returning (rate, channels, width, frames).

    Tier 1 must not trust the library that wrote the file, so the header is
    re-derived from the bytes: ``RIFF``/``WAVE`` magic, an aligned block size, and
    ``data_bytes == num_samples * num_channels * bytes_per_sample``.
    """
    if len(data) < 44:
        raise ValueError(f"WAV file is {len(data)} bytes, too short for a PCM header")
    if data[0:4] != _WAV_RIFF:
        raise ValueError("invalid WAV RIFF magic")
    if data[8:12] != _WAV_WAVE:
        raise ValueError("invalid WAV WAVE magic")
    (riff_size,) = struct.unpack("<I", data[4:8])
    if riff_size + 8 != len(data):
        raise ValueError(f"WAV RIFF size {riff_size} does not match file length {len(data)}")
    offset = 12
    fmt: tuple[int, int, int, int] | None = None
    data_bytes: int | None = None
    data_offset: int | None = None
    while offset + 8 <= len(data):
        tag = data[offset : offset + 4]
        (size,) = struct.unpack("<I", data[offset + 4 : offset + 8])
        body = data[offset + 8 : offset + 8 + size]
        if len(body) != size:
            raise ValueError(f"truncated WAV chunk {tag!r}")
        if tag == b"fmt ":
            audio_format, channels, sample_rate, _byte_rate, block_align, bits = struct.unpack(
                "<HHIIHH", body[:16]
            )
            if audio_format != 1:
                raise ValueError(f"only PCM WAV is supported, got format {audio_format}")
            if block_align != channels * (bits // 8):
                raise ValueError(f"WAV block align {block_align} is inconsistent")
            if sample_rate <= 0 or channels <= 0 or bits % 8 != 0:
                raise ValueError("WAV fmt chunk declares an impossible stream")
            fmt = (sample_rate, channels, bits // 8, block_align)
        elif tag == b"data":
            data_bytes = size
            data_offset = offset + 8
        offset += 8 + size + (size % 2)
    if fmt is None:
        raise ValueError("WAV has no fmt chunk")
    if data_bytes is None or data_offset is None:
        raise ValueError("WAV has no data chunk")
    sample_rate, channels, width, block_align = fmt
    if data_bytes % block_align != 0:
        raise ValueError(
            f"WAV data length {data_bytes} is not a whole number of {block_align}-byte frames"
        )
    frame_count = data_bytes // block_align
    if data_bytes != frame_count * channels * width:  # pragma: no cover
        # unreachable: the fmt proof pins block_align to channels x width
        raise ValueError(
            f"WAV data_bytes {data_bytes} != samples {frame_count} * channels "
            f"{channels} * bytes {width}"
        )
    return sample_rate, channels, width, frame_count


def decode_pcm_wav(data: bytes) -> WavPcm:
    """Decode a 16-bit PCM WAV after the independent header proof."""
    sample_rate, channels, width, frame_count = parse_wav_header(data)
    if width != 2:
        raise ValueError(f"only 16-bit PCM is supported, got {width * 8}-bit")
    data_offset = data.find(b"data")
    frame_bytes = frame_count * channels * width
    return WavPcm(
        sample_rate=sample_rate,
        channels=channels,
        sample_width=width,
        frame_count=frame_count,
        frames=data[data_offset + 8 : data_offset + 8 + frame_bytes],
    )


def encode_pcm_wav(
    samples: Sequence[int], *, sample_rate: int, channels: int = 1, sample_width: int = 2
) -> bytes:
    """Encode interleaved 16-bit PCM samples as a canonical 44-byte-header WAV."""
    require_int(sample_rate, "sample_rate", minimum=1)
    require_int(channels, "channels", minimum=1)
    if sample_width != 2:
        raise ValueError("encode_pcm_wav only writes 16-bit PCM")
    if len(samples) % channels != 0:
        raise ValueError(f"sample count {len(samples)} is not a multiple of {channels} channels")
    clipped: list[int] = []
    for index, value in enumerate(samples):
        exact = require_int(value, f"samples[{index}]")
        if not -32768 <= exact <= 32767:
            raise ValueError(f"samples[{index}] = {exact} is outside the 16-bit range")
        clipped.append(exact)
    frames = struct.pack(f"<{len(clipped)}h", *clipped)
    data_bytes = len(frames)
    block_align = channels * 2
    return (
        _WAV_RIFF
        + struct.pack("<I", 36 + data_bytes)
        + _WAV_WAVE
        + b"fmt "
        + struct.pack(
            "<IHHIIHH", 16, 1, channels, sample_rate, sample_rate * block_align, block_align, 16
        )
        + b"data"
        + struct.pack("<I", data_bytes)
        + frames
    )


# --------------------------------------------------------------------------- #
# Engine envelope
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class EngineResourceProfile:
    """What one engine needs, and what it is expected to cost and to risk."""

    cpu_cores: int
    ram_mb: int
    vram_mb: int
    disk_mb: int
    requires_gpu: bool
    requires_network_egress: bool
    estimated_latency_ms: float
    estimated_cost_units: float
    base_failure_risk: float
    quality_mean: float
    quality_std: float

    def __post_init__(self) -> None:
        require_int(self.cpu_cores, "cpu_cores", minimum=1)
        require_int(self.ram_mb, "ram_mb", minimum=0)
        require_int(self.vram_mb, "vram_mb", minimum=0)
        require_int(self.disk_mb, "disk_mb", minimum=0)
        require_bool(self.requires_gpu, "requires_gpu")
        require_bool(self.requires_network_egress, "requires_network_egress")
        require_float(self.estimated_latency_ms, "estimated_latency_ms", minimum=0.0)
        require_float(self.estimated_cost_units, "estimated_cost_units", minimum=0.0)
        require_unit_interval(self.base_failure_risk, "base_failure_risk")
        require_unit_interval(self.quality_mean, "quality_mean")
        require_float(self.quality_std, "quality_std", minimum=0.0)

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "cpu_cores": self.cpu_cores,
            "ram_mb": self.ram_mb,
            "vram_mb": self.vram_mb,
            "disk_mb": self.disk_mb,
            "requires_gpu": self.requires_gpu,
            "requires_network_egress": self.requires_network_egress,
            "estimated_latency_ms": self.estimated_latency_ms,
            "estimated_cost_units": self.estimated_cost_units,
            "base_failure_risk": self.base_failure_risk,
            "quality_mean": self.quality_mean,
            "quality_std": self.quality_std,
        }


@dataclass(frozen=True)
class EngineManifest:
    """The self-description every adapter must publish."""

    engine_id: str
    family: EngineFamily
    engine_version: str
    abi_version: str
    supported_operations: tuple[str, ...]
    determinism: DeterminismTier
    supports_preview: bool
    supports_master: bool
    resource_profile: EngineResourceProfile
    required_kernels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require_str(self.engine_id, "engine_id")
        require_enum(self.family, EngineFamily, "family")
        require_str(self.engine_version, "engine_version")
        require_str(self.abi_version, "abi_version")
        require_enum(self.determinism, DeterminismTier, "determinism")
        require_bool(self.supports_preview, "supports_preview")
        require_bool(self.supports_master, "supports_master")
        if not isinstance(self.resource_profile, EngineResourceProfile):
            raise TypeError("resource_profile must be an EngineResourceProfile")
        for attribute in ("supported_operations", "required_kernels"):
            value = getattr(self, attribute)
            if not isinstance(value, tuple):
                raise TypeError(f"{attribute} must be a tuple, not {type(value).__name__}")
            for index, item in enumerate(value):
                require_str(item, f"{attribute}[{index}]")
        if len(set(self.supported_operations)) != len(self.supported_operations):
            raise ValueError("supported_operations contains duplicates")
        if not self.supported_operations:
            raise ValueError("an engine must declare at least one supported operation")

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "engine_id": self.engine_id,
            "family": self.family.value,
            "engine_version": self.engine_version,
            "abi_version": self.abi_version,
            "supported_operations": list(self.supported_operations),
            "determinism": self.determinism.value,
            "supports_preview": self.supports_preview,
            "supports_master": self.supports_master,
            "resource_profile": self.resource_profile.to_jcs_dict(),
            "required_kernels": list(self.required_kernels),
        }


@dataclass(frozen=True)
class EnginePreflightReport:
    """Whether an engine may run a request on this hardware right now."""

    ready: bool
    epistemic_state: VerificationEpistemicState
    reason: str
    missing_kernels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require_bool(self.ready, "ready")
        require_enum(self.epistemic_state, VerificationEpistemicState, "epistemic_state")
        require_str(self.reason, "reason")
        if self.ready and self.epistemic_state is not VerificationEpistemicState.PASS:
            raise ValueError("a ready preflight must be PASS")
        if not self.ready and self.epistemic_state is VerificationEpistemicState.PASS:
            raise ValueError("a non-ready preflight cannot be PASS")


@dataclass(frozen=True)
class EngineExecutionRequest:
    """One immutable execution order. Equality is by ``parameters_digest``."""

    execution_id: str
    project_id: str
    tenant_id: str
    base_revision_id: str
    operation_id: str
    output_class: EngineOutputClass
    input_asset_paths: tuple[str, ...]
    input_asset_digests: tuple[str, ...]
    authorized_asset_root: str
    staging_output_dir: str
    parameters: Mapping[str, object] = field(compare=False)
    parameters_digest: str = ""
    timebase: RationalMediaTimebase = field(
        default_factory=lambda: RationalMediaTimebase(frame_rate_num=24)
    )
    color_profile: ColorimetricProfile = field(default_factory=ColorimetricProfile)
    idempotency_key: str = ""
    fencing_epoch: int = 1
    deadline_ms: int = 30000
    seed: int = 0

    def __post_init__(self) -> None:
        for attribute in (
            "execution_id",
            "project_id",
            "tenant_id",
            "base_revision_id",
            "operation_id",
            "authorized_asset_root",
            "staging_output_dir",
        ):
            require_str(getattr(self, attribute), attribute)
        require_enum(self.output_class, EngineOutputClass, "output_class")
        if not isinstance(self.input_asset_paths, tuple):
            raise TypeError("input_asset_paths must be a tuple")
        if not isinstance(self.input_asset_digests, tuple):
            raise TypeError("input_asset_digests must be a tuple")
        if len(self.input_asset_paths) != len(self.input_asset_digests):
            raise ValueError(
                f"{len(self.input_asset_paths)} input paths but "
                f"{len(self.input_asset_digests)} input digests"
            )
        if not isinstance(self.parameters, Mapping):
            raise TypeError("parameters must be a Mapping")
        object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))
        if self.parameters_digest:
            require_str(self.parameters_digest, "parameters_digest")
        if not isinstance(self.timebase, RationalMediaTimebase):
            raise TypeError("timebase must be a RationalMediaTimebase")
        if not isinstance(self.color_profile, ColorimetricProfile):
            raise TypeError("color_profile must be a ColorimetricProfile")
        require_int(self.fencing_epoch, "fencing_epoch", minimum=0)
        require_int(self.deadline_ms, "deadline_ms", minimum=1)
        require_int(self.seed, "seed", minimum=0)
        if self.idempotency_key:
            require_str(self.idempotency_key, "idempotency_key")

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "execution_id": self.execution_id,
            "project_id": self.project_id,
            "tenant_id": self.tenant_id,
            "base_revision_id": self.base_revision_id,
            "operation_id": self.operation_id,
            "output_class": self.output_class.value,
            "input_asset_digests": list(self.input_asset_digests),
            "parameters_digest": self.parameters_digest,
            "timebase": self.timebase.to_jcs_dict(),
            "color_profile": self.color_profile.to_jcs_dict(),
            "idempotency_key": self.idempotency_key,
            "fencing_epoch": self.fencing_epoch,
            "deadline_ms": self.deadline_ms,
            "seed": self.seed,
        }


@dataclass(frozen=True)
class EngineExecutionResult:
    """What an engine returns. ``VERIFIED_ARTIFACT`` is structurally refused."""

    execution_id: str
    engine_id: str
    engine_version: str
    output_class: EngineOutputClass
    status: ExecutionStatus
    execution_key: str
    fencing_epoch: int
    candidate_artifact_path: str | None
    candidate_artifact_digest: str | None
    candidate_size_bytes: int
    evidence_payload: Mapping[str, object] = field(compare=False, default_factory=dict)
    evidence_digest: str = ""
    epistemic_verdict: VerificationEpistemicState = VerificationEpistemicState.UNOBSERVED
    quality_score: float = 0.0
    quality_uncertainty: float = 0.0
    diagnostics: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for attribute in ("execution_id", "engine_id", "engine_version", "execution_key"):
            require_str(getattr(self, attribute), attribute)
        require_enum(self.output_class, EngineOutputClass, "output_class")
        require_enum(self.status, ExecutionStatus, "status")
        require_enum(self.epistemic_verdict, VerificationEpistemicState, "epistemic_verdict")
        require_int(self.fencing_epoch, "fencing_epoch", minimum=0)
        require_int(self.candidate_size_bytes, "candidate_size_bytes", minimum=0)
        if not isinstance(self.evidence_payload, Mapping):
            raise TypeError("evidence_payload must be a Mapping")
        object.__setattr__(self, "evidence_payload", MappingProxyType(dict(self.evidence_payload)))
        require_str(self.evidence_digest, "evidence_digest")
        require_unit_interval(self.quality_score, "quality_score")
        require_float(self.quality_uncertainty, "quality_uncertainty", minimum=0.0)
        if not isinstance(self.diagnostics, tuple):
            raise TypeError("diagnostics must be a tuple")
        for index, item in enumerate(self.diagnostics):
            require_str(item, f"diagnostics[{index}]")
        if self.output_class is EngineOutputClass.VERIFIED_ARTIFACT:
            raise ValueError(
                "an engine adapter may never emit VERIFIED_ARTIFACT: only "
                "IndependentMasterVerifier.promote_to_verified_artifact can seal one "
                "(fail-closed construction lock)"
            )
        if self.status is ExecutionStatus.SUCCEEDED:
            if self.candidate_artifact_path is None or self.candidate_artifact_digest is None:
                raise ValueError("a SUCCEEDED result must name its candidate artifact")
            if self.candidate_size_bytes <= 0:
                raise ValueError("a SUCCEEDED result must have a non-empty artifact")
            if self.epistemic_verdict not in (
                VerificationEpistemicState.PASS,
                VerificationEpistemicState.PARTIAL,
                VerificationEpistemicState.UNOBSERVED,
            ):
                raise ValueError(
                    f"a SUCCEEDED result cannot carry verdict {self.epistemic_verdict.value}"
                )
            return
        if (
            self.candidate_artifact_path is not None
            or self.candidate_artifact_digest is not None
            or self.candidate_size_bytes != 0
        ):
            raise ValueError("a non-SUCCEEDED result must not publish an artifact")
        required_verdict = {
            ExecutionStatus.FAILED: VerificationEpistemicState.VIOLATED,
            ExecutionStatus.BLOCKED: VerificationEpistemicState.BLOCKED,
            ExecutionStatus.CANCELLED: VerificationEpistemicState.UNOBSERVED,
        }[self.status]
        if self.epistemic_verdict is not required_verdict:
            raise ValueError(
                f"status {self.status.value} requires verdict {required_verdict.value}, "
                f"got {self.epistemic_verdict.value}"
            )

    @property
    def produced_artifact(self) -> bool:
        """Whether this result published a candidate for verification."""
        return self.status is ExecutionStatus.SUCCEEDED

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "execution_id": self.execution_id,
            "engine_id": self.engine_id,
            "engine_version": self.engine_version,
            "output_class": self.output_class.value,
            "status": self.status.value,
            "execution_key": self.execution_key,
            "fencing_epoch": self.fencing_epoch,
            "candidate_artifact_digest": self.candidate_artifact_digest,
            "candidate_size_bytes": self.candidate_size_bytes,
            "evidence_digest": self.evidence_digest,
            "epistemic_verdict": self.epistemic_verdict.value,
            "quality_score": self.quality_score,
            "quality_uncertainty": self.quality_uncertainty,
            "diagnostics": list(self.diagnostics),
        }


def compute_deterministic_execution_key(
    *,
    input_digests: Sequence[str],
    plan_digest: str,
    engine_id: str,
    engine_version: str,
    abi_version: str,
    parameters_digest: str,
    color_profile: ColorimetricProfile,
    timebase: RationalMediaTimebase,
    seed: int,
) -> str:
    """``SHA256(b"NEF\\x00" || JCS({inputs, plan, engine, params, color, time, seed}))``."""
    if not isinstance(color_profile, ColorimetricProfile):
        raise TypeError("color_profile must be a ColorimetricProfile")
    if not isinstance(timebase, RationalMediaTimebase):
        raise TypeError("timebase must be a RationalMediaTimebase")
    require_int(seed, "seed", minimum=0)
    payload: dict[str, object] = {
        "inputs": list(input_digests),
        "plan_digest": plan_digest,
        "engine_id": engine_id,
        "engine_version": engine_version,
        "abi_version": abi_version,
        "parameters_digest": parameters_digest,
        "color_profile": color_profile.to_jcs_dict(),
        "timebase": timebase.to_jcs_dict(),
        "seed": seed,
    }
    return _SHA256_PREFIX + sha256_hex(NEF_DOMAIN_PREFIX + jcs_bytes(payload))


@runtime_checkable
class EngineContract(Protocol):
    """The protocol every engine driver must satisfy to enter the registry."""

    @property
    def manifest(self) -> EngineManifest:
        """The published self-description of this engine."""

    def execute(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        """Run one execution order; the result can never be a verified artifact."""


class EngineAdapter:
    """Convenience base class for engine drivers (see :class:`EngineContract`).

    ``manifest`` is a plain attribute so a driver assigns it in ``__init__``; the
    protocol is what enforces that it exists and is an :class:`EngineManifest`.
    """

    manifest: EngineManifest

    def execute(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        raise NotImplementedError("an engine adapter must implement execute()")


def verify_input_binding(request: EngineExecutionRequest) -> tuple[Path, ...]:
    """Re-hash every declared input and refuse a digest mismatch (fail closed)."""
    resolved: list[Path] = []
    for path, expected in zip(request.input_asset_paths, request.input_asset_digests, strict=True):
        authorized = authorize_regular_file(path, request.authorized_asset_root)
        payload = read_regular_file(authorized)
        if not digest_matches(sha256_hex(payload), expected):
            raise ValueError(f"input digest mismatch for {authorized.name}")
        resolved.append(authorized)
    return tuple(resolved)
