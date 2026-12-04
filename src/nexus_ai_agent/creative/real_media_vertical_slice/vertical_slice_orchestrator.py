"""Production vertical-slice orchestrator: WAL claims, real render, sealed passports.

The durable contract has three phases and only the first and third hold a
database lock.  Phase 2 — decode, effect stack, encode, fsync, independent
re-decode — can take seconds or minutes and runs **outside** any transaction, so
a slow render never blocks another project's claim.

* **Phase 1** (``BEGIN IMMEDIATE``): verify the Law R31 actor, check the project
  allowlist, and reserve ``(project_id, idempotency_key)`` as ``IN_PROGRESS`` —
  replaying a completed identical request, or refusing a different one with
  :class:`IdempotencyConflictError`.
* **Phase 2** (no lock): render real bytes into CAS atomically
  (``fsync(file) -> os.replace -> fsync(parent)``) and prove them with an
  independent re-decode.
* **Phase 3** (``BEGIN IMMEDIATE``): re-verify the actor is still ``ACTIVE``,
  chain the predecessor passport, build the RFC 6962 Merkle root over seven
  stage receipts, HMAC-sign the passport, and commit ``COMPLETED``.

The signing key is durable, not per-process: an orchestrator restarted on the
same database must verify every passport the previous process sealed.

**Actor authority.** The ``media_slice_actors`` row is the single authority for
the actor role.  The request body's ``actor_role`` and the optional
``X-Studio-Caller-Role`` header are *claims* only: both are compared with the
durable role inside the same ``BEGIN IMMEDIATE`` that guards the claim, and a
disagreement is an :class:`ActorRoleMismatchError` (HTTP 403).  The role written
into the passport and into a revision decision always comes from the row.  The
``actor_id`` itself is still asserted by the caller; it is authenticated only by
the shared dashboard credential (``identity_assurance`` =
``SHARED_CREDENTIAL_ASSERTED_ACTOR``).
"""

from __future__ import annotations

import hashlib
import hmac
import hmac as hmac_mod
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

import numpy as np

from nexus_ai_agent.creative.audio_engine.spine_lineage import (
    merkle_leaf_hash,
    merkle_root,
)
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
    DEFAULT_LIMITS,
    IndependentDecodeProbeReport,
    MediaDecodeError,
    MediaLimits,
    MediaSliceConfigurationError,
    MediaSliceError,
    RationalTime,
    RationalTimeSpan,
    decode_media,
    encode_media_container,
    probe_and_verify_decoded_output,
    require_regular_media_file,
    sha256_file,
)
from nexus_ai_agent.creative.real_media_vertical_slice.portrait_scene_omega_executor import (
    ALL_OPERATIONS,
    PortraitSceneOmegaExecutor,
    StackOutcome,
)

__all__ = [
    "ActorNotAuthorizedError",
    "ActorRoleMismatchError",
    "ExecutionResult",
    "FullMediaPassportAudit",
    "IdempotencyConflictError",
    "ProjectNotAllowedError",
    "RealMediaArtifactPassport",
    "RealMediaVerticalSliceOrchestrator",
    "RevisionDecision",
    "SliceActor",
    "SliceRequestValidationError",
    "SliceRevisionDecisionError",
    "SliceStateError",
    "VerticalSliceRequest",
    "configured_projects",
]

PASSPORT_SCHEMA: Final[str] = "nexus.media_slice.passport.v1"
ZERO_SHA256: Final[str] = "0" * 64
ALLOWED_ROLES: Final[frozenset[str]] = frozenset({"studio_admin", "renderer"})
CROSSFADE_LAWS: Final[tuple[str, ...]] = ("cut", "dissolve_12f", "dissolve_24f")
EXPORT_PROFILES: Final[tuple[str, str]] = ("lossless_avi", "web_mp4")
DECISIONS: Final[tuple[str, str]] = ("ACCEPT", "REJECT")

_PROJECT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class SliceRequestValidationError(MediaSliceError):
    """The request is structurally invalid (maps to HTTP 422)."""


class ProjectNotAllowedError(MediaSliceError):
    """The project is not in the deployment allowlist (maps to HTTP 403)."""


class ActorNotAuthorizedError(MediaSliceError):
    """The Law R31 actor is unknown, inactive, or in a disallowed role (HTTP 403)."""


class ActorRoleMismatchError(ActorNotAuthorizedError):
    """A claimed actor role disagrees with the durable actor row (HTTP 403)."""


class IdempotencyConflictError(MediaSliceError):
    """An idempotency key was reused for a different request (maps to HTTP 409)."""


class SliceStateError(MediaSliceError):
    """A claim is already in progress for this key (maps to HTTP 409)."""


class ClaimEpochStaleError(SliceStateError):
    """A worker whose claim was superseded tried to write (LK-1).

    The lease is fenced by ``claim_epoch``: a reclaim increments the epoch, so a
    worker that wakes up after its lease expired can neither seal the passport nor
    delete the row the new owner now holds.  It is a :class:`SliceStateError`
    because the HTTP answer is the same ``409`` as any other state refusal -- the
    difference is which one, and that is what the log records.
    """


class SliceRevisionDecisionError(MediaSliceError):
    """A revision decision is invalid for the current passport state."""


# --------------------------------------------------------------------------- #
# Requests, actors and results
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SliceActor:
    """The authenticated Law R31 actor bound to an operation.

    Neither field is a client claim (G1 / ID-1).  ``actor_id`` is the principal
    the deployment binds to its credential -- resolved server-side by
    :func:`nexus_ai_agent.api.studio_workbench_api.resolve_caller_identity` --
    and ``role`` is an *optional* server-side assertion.  The durable
    ``media_slice_actors`` row is the single authority for the media-slice role:
    ``_require_actor`` re-reads it inside ``BEGIN IMMEDIATE``, refuses any
    disagreement with a non-``None`` ``role``, and otherwise returns the row's
    role.  The HTTP surface passes ``role=None`` because the Studio role scale
    (``studio_viewer``/``studio_operator``/``studio_admin``) is a different
    vocabulary from the render scale (``studio_admin``/``renderer``); conflating
    them would silently widen one of the two.

    There is deliberately no caller-role-header field: the header is ignored on
    this surface, so there is no channel through which a request could assert a
    role.
    """

    actor_id: str
    role: str | None = None
    status: str = "ACTIVE"

    def __post_init__(self) -> None:
        if not self.actor_id:
            raise SliceRequestValidationError("actor_id must be non-empty")
        if self.role is not None and self.role not in ALLOWED_ROLES:
            raise ActorNotAuthorizedError(f"role {self.role!r} is not permitted")


@dataclass(frozen=True)
class VerticalSliceRequest:
    """One complete, exact vertical-slice request."""

    project_id: str
    idempotency_key: str
    source_path: str
    source_in: Fraction
    source_out: Fraction
    frame_rate: Fraction
    operations: tuple[str, ...]
    crossfade_law: str = "cut"
    export_profile: str = "lossless_avi"
    #: The user path relative to the authorised root (G2 / FS-1).  Never an
    #: absolute server path; empty when the caller stages outside a root.
    source_relative_path: str = ""

    def __post_init__(self) -> None:
        if not _PROJECT_ID.fullmatch(self.project_id):
            raise SliceRequestValidationError(f"invalid project_id: {self.project_id!r}")
        if not _IDEMPOTENCY_KEY.fullmatch(self.idempotency_key):
            raise SliceRequestValidationError(f"invalid idempotency_key: {self.idempotency_key!r}")
        if not self.source_path:
            raise SliceRequestValidationError("source_path must be non-empty")
        for name in ("source_in", "source_out", "frame_rate"):
            value = getattr(self, name)
            if not isinstance(value, Fraction):
                raise TypeError(f"{name} must be an exact Fraction, got {type(value).__name__}")
        if self.source_out <= self.source_in:
            raise SliceRequestValidationError("source_out must be greater than source_in")
        if self.frame_rate <= 0:
            raise SliceRequestValidationError("frame_rate must be positive")
        if not self.operations:
            raise SliceRequestValidationError("operations must not be empty")
        unknown = [name for name in self.operations if name not in ALL_OPERATIONS]
        if unknown:
            raise SliceRequestValidationError(f"unknown operations: {unknown}")
        if self.crossfade_law not in CROSSFADE_LAWS:
            raise SliceRequestValidationError(f"unknown crossfade_law: {self.crossfade_law!r}")
        if self.export_profile not in EXPORT_PROFILES:
            raise SliceRequestValidationError(f"unknown export_profile: {self.export_profile!r}")

    @property
    def span(self) -> RationalTimeSpan:
        return RationalTimeSpan(RationalTime(self.source_in), RationalTime(self.source_out))


@dataclass(frozen=True)
class RealMediaArtifactPassport:
    """The signed evidence that a slice's bytes exist and decode as claimed."""

    schema: str
    project_id: str
    idempotency_key: str
    request_sha256: str
    actor_id: str
    actor_role: str
    source_file_sha256: str
    source_relative_path: str
    source_in: str
    source_out: str
    frame_rate: str
    operations: tuple[str, ...]
    crossfade_law: str
    export_profile: str
    frame_count: int
    width: int
    height: int
    cas_sha256: str
    cas_byte_size: int
    cas_path: str
    container_format: str
    merkle_root_hex: str
    stage_receipts: tuple[dict[str, object], ...]
    sequence: int
    prev_passport_sha256: str
    psnr_db: float | None
    ssim: float | None
    delta_e_2000: float | None
    lufs: float | None
    true_peak_dbtp: float | None
    bit_exact: bool
    created_at: str
    signature_hex: str = ""

    def signable(self) -> dict[str, object]:
        """Every signed field, in a deterministic order, without the signature."""
        return {
            "schema": self.schema,
            "project_id": self.project_id,
            "idempotency_key": self.idempotency_key,
            "request_sha256": self.request_sha256,
            "actor_id": self.actor_id,
            "actor_role": self.actor_role,
            "source_file_sha256": self.source_file_sha256,
            "source_relative_path": self.source_relative_path,
            "source_in": self.source_in,
            "source_out": self.source_out,
            "frame_rate": self.frame_rate,
            "operations": list(self.operations),
            "crossfade_law": self.crossfade_law,
            "export_profile": self.export_profile,
            "frame_count": self.frame_count,
            "width": self.width,
            "height": self.height,
            "cas_sha256": self.cas_sha256,
            "cas_byte_size": self.cas_byte_size,
            "cas_path": self.cas_path,
            "container_format": self.container_format,
            "merkle_root_hex": self.merkle_root_hex,
            "stage_receipts": list(self.stage_receipts),
            "sequence": self.sequence,
            "prev_passport_sha256": self.prev_passport_sha256,
            "psnr_db": self.psnr_db,
            "ssim": self.ssim,
            "delta_e_2000": self.delta_e_2000,
            "lufs": self.lufs,
            "true_peak_dbtp": self.true_peak_dbtp,
            "bit_exact": self.bit_exact,
            "created_at": self.created_at,
        }

    def as_dict(self) -> dict[str, object]:
        payload = self.signable()
        payload["signature_hex"] = self.signature_hex
        return payload

    def sha256(self) -> str:
        return hashlib.sha256(_canonical(self.as_dict())).hexdigest()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RealMediaArtifactPassport:
        return cls(
            schema=str(data["schema"]),
            project_id=str(data["project_id"]),
            idempotency_key=str(data["idempotency_key"]),
            request_sha256=str(data["request_sha256"]),
            actor_id=str(data["actor_id"]),
            actor_role=str(data["actor_role"]),
            source_file_sha256=str(data["source_file_sha256"]),
            source_relative_path=str(data.get("source_relative_path", "")),
            source_in=str(data["source_in"]),
            source_out=str(data["source_out"]),
            frame_rate=str(data["frame_rate"]),
            operations=tuple(str(value) for value in data["operations"]),
            crossfade_law=str(data["crossfade_law"]),
            export_profile=str(data["export_profile"]),
            frame_count=int(data["frame_count"]),
            width=int(data["width"]),
            height=int(data["height"]),
            cas_sha256=str(data["cas_sha256"]),
            cas_byte_size=int(data["cas_byte_size"]),
            cas_path=str(data["cas_path"]),
            container_format=str(data["container_format"]),
            merkle_root_hex=str(data["merkle_root_hex"]),
            stage_receipts=tuple(dict(receipt) for receipt in data["stage_receipts"]),
            sequence=int(data["sequence"]),
            prev_passport_sha256=str(data["prev_passport_sha256"]),
            psnr_db=_optional_float(data.get("psnr_db")),
            ssim=_optional_float(data.get("ssim")),
            delta_e_2000=_optional_float(data.get("delta_e_2000")),
            lufs=_optional_float(data.get("lufs")),
            true_peak_dbtp=_optional_float(data.get("true_peak_dbtp")),
            bit_exact=bool(data["bit_exact"]),
            created_at=str(data["created_at"]),
            signature_hex=str(data.get("signature_hex", "")),
        )


@dataclass(frozen=True)
class ExecutionResult:
    """A sealed slice: passport, independent probe report and replay flag."""

    passport: RealMediaArtifactPassport
    report: IndependentDecodeProbeReport | None
    replayed: bool


@dataclass(frozen=True)
class FullMediaPassportAudit:
    """The verdict of the full chain audit (schema + HMAC + Merkle + CAS + decode)."""

    valid: bool
    reason: str | None
    reasons: tuple[str, ...]
    passport: RealMediaArtifactPassport | None

    @property
    def ok(self) -> bool:
        return self.valid


@dataclass(frozen=True)
class RevisionDecision:
    project_id: str
    idempotency_key: str
    decision: str
    actor_id: str
    note: str
    created_at: str


# --------------------------------------------------------------------------- #
# Serialisation and time helpers
# --------------------------------------------------------------------------- #


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    raise TypeError(f"expected a numeric JSON value, got {type(value).__name__}")


def _finite_or_none(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return float(value)


def _json_safe(value: object) -> object:
    """Replace non-JSON floats with ``None`` so every digest is reproducible."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, np.generic):
        return _json_safe(value.item())
    return value


def _canonical(value: object) -> bytes:
    return json.dumps(
        _json_safe(value), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _fraction_text(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


#: Bounds the lease lives inside.  Below a minute a slow render would reclaim its
#: own claim; above a day a crashed worker would block the key for a day.
CLAIM_TTL_MIN_S: Final[int] = 60
CLAIM_TTL_MAX_S: Final[int] = 86400
CLAIM_TTL_DEFAULT_S: Final[int] = 900


def _claim_ttl_seconds(explicit: int | None = None) -> int:
    """Resolve ``NEXUS_MEDIA_SLICE_CLAIM_TTL_S``; refuse nonsense (LK-1).

    Unset means the 900 s default.  A value outside ``[60, 86400]``, a bool, a
    non-integer or a negative number is a configuration error, not a fallback:
    silently clamping would hide a typo that decides how long a dead worker owns
    the key.
    """
    if explicit is not None:
        return _require_ttl(explicit, "claim_ttl_s")
    raw = os.getenv("NEXUS_MEDIA_SLICE_CLAIM_TTL_S")
    if raw is None or not raw.strip():
        return CLAIM_TTL_DEFAULT_S
    try:
        value = int(raw.strip())
    except ValueError:
        raise MediaSliceConfigurationError(
            f"NEXUS_MEDIA_SLICE_CLAIM_TTL_S must be an integer, got {raw!r}"
        ) from None
    return _require_ttl(value, "NEXUS_MEDIA_SLICE_CLAIM_TTL_S")


def _require_ttl(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MediaSliceConfigurationError(f"{name} must be an int, got {type(value).__name__}")
    if not CLAIM_TTL_MIN_S <= value <= CLAIM_TTL_MAX_S:
        raise MediaSliceConfigurationError(
            f"{name} must be within [{CLAIM_TTL_MIN_S}, {CLAIM_TTL_MAX_S}], got {value}"
        )
    return int(value)


def _lease_deadline_ns() -> int:
    """Wall-clock nanoseconds, the unit the lease is stored in."""
    return time.time_ns()


def _decode_key(configured: str) -> bytes:
    text = configured.strip()
    try:
        key = bytes.fromhex(text)
    except ValueError:
        key = text.encode("utf-8")
    _require_key_length(key)
    return key


#: The single key identity the media slice uses.  A rotation would add an id and
#: keep the old one readable; this round introduces the mechanism, not a policy.
MEDIA_SLICE_KEY_ID: Final[str] = "media-slice-key-1"
#: Domain separator for the fingerprint, so the digest cannot be reused as a MAC.
_KEY_FINGERPRINT_CONTEXT: Final[bytes] = b"nexus-media-slice-key-id-v1"


def media_slice_key_fingerprint(key: bytes) -> str:
    """``hex(HMAC-SHA256(key, b"nexus-media-slice-key-id-v1"))`` (64 hex chars).

    A fingerprint is not a key: it identifies *which* key sealed a passport and
    lets the orchestrator notice a swapped keyring, and it reveals nothing usable
    to someone who reads the database.
    """
    _require_key_length(key)
    return hmac_mod.new(key, _KEY_FINGERPRINT_CONTEXT, hashlib.sha256).hexdigest()


def _fsync_directory(path: Path) -> None:
    """``fsync`` a directory so a rename/create inside it is durable (FS-1/Inv 14)."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _require_key_length(key: bytes) -> None:
    if len(key) < 32:
        raise MediaSliceConfigurationError("signing key must be at least 32 bytes")


def configured_projects() -> list[str]:
    """Project ids the deployment exposes (``NEXUS_STUDIO_PROJECT_IDS``)."""
    raw = os.getenv("NEXUS_STUDIO_PROJECT_IDS", "")
    return sorted(
        {
            item.strip()
            for item in raw.split(",")
            if item.strip() and _PROJECT_ID.fullmatch(item.strip())
        }
    )


def _to_uint8_frames(frames: np.ndarray) -> np.ndarray:
    array = np.clip(np.asarray(frames, dtype=np.float64), 0.0, 1.0)
    return np.round(array * 255.0).astype(np.uint8)


def _apply_crossfade(frames: np.ndarray, law: str) -> np.ndarray:
    """Head/tail cosine dissolve ramp; ``cut`` leaves the frames untouched."""
    lengths = {"cut": 0, "dissolve_12f": 12, "dissolve_24f": 24}
    span = min(lengths[law], frames.shape[0] // 2)
    if span <= 0:
        return frames
    out = frames.astype(np.float64).copy()
    phase = (np.arange(span) + 0.5) / span
    ramp = 0.5 - 0.5 * np.cos(np.pi * phase)
    out[:span] *= ramp[:, None, None, None]
    out[-span:] *= ramp[::-1][:, None, None, None]
    return np.round(np.clip(out, 0.0, 255.0)).astype(np.uint8)


def _is_regular_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode)


# --------------------------------------------------------------------------- #
# Orchestrator
# --------------------------------------------------------------------------- #

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS media_slice_actors (
        actor_id TEXT PRIMARY KEY,
        role TEXT NOT NULL,
        status TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS media_slice_claims (
        project_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_sha256 TEXT NOT NULL,
        status TEXT NOT NULL,
        cas_path TEXT,
        cas_sha256 TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        claim_epoch INTEGER NOT NULL DEFAULT 0,
        lease_expires_ns INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (project_id, idempotency_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS media_slice_passports (
        project_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        passport_json TEXT NOT NULL,
        passport_sha256 TEXT NOT NULL,
        prev_passport_sha256 TEXT NOT NULL,
        cas_path TEXT NOT NULL,
        cas_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (project_id, idempotency_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS media_slice_keyring_v2 (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        key_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS media_slice_decisions (
        project_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        decision TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        note TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (project_id, idempotency_key)
    )
    """,
)


class RealMediaVerticalSliceOrchestrator:
    """Durable, restart-safe vertical-slice engine over SQLite WAL + CAS."""

    def __init__(
        self,
        *,
        db_path: Path | str,
        cas_dir: Path | str,
        require_configured_key: bool = False,
        allowed_projects: Sequence[str] | None = None,
        limits: MediaLimits = DEFAULT_LIMITS,
        executor: PortraitSceneOmegaExecutor | None = None,
        claim_ttl_s: int | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._cas_dir = Path(cas_dir)
        self._cas_dir.mkdir(parents=True, exist_ok=True)
        self._limits = limits
        self._executor = executor or PortraitSceneOmegaExecutor()
        self._allowed_projects = (
            frozenset(allowed_projects)
            if allowed_projects is not None
            else frozenset(configured_projects())
        )
        self._closed = False
        self._claim_ttl_s = _claim_ttl_seconds(claim_ttl_s)
        connection = self._connection()
        try:
            # The legacy key migration runs first and in autocommit: it needs
            # ``VACUUM``, which SQLite refuses inside an explicit transaction.
            self._migrate_legacy_keyring(connection)
            connection.execute("BEGIN IMMEDIATE")
            try:
                for statement in _SCHEMA:
                    connection.execute(statement)
                self._migrate_claim_lease_columns(connection)
                self._signing_key = self._load_or_create_key(
                    connection, require_configured_key=require_configured_key
                )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()
            self._secure_database_files()

    # -- lifecycle --------------------------------------------------------- #

    def __enter__(self) -> RealMediaVerticalSliceOrchestrator:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._closed = True

    def _secure_database_files(self) -> None:
        """Make the ledger, its WAL and its SHM sides owner-only (KY-1).

        SQLite creates the ``-wal``/``-shm`` sides with the permissions of the
        main database file, so securing the main file first is what makes the
        other two private; any side file that already exists is re-moded too.
        """
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self._db_path) + suffix)
            if candidate.exists():
                try:
                    os.chmod(candidate, 0o600)
                except OSError:  # pragma: no cover - not our file after all
                    continue

    def _connection(self) -> sqlite3.Connection:
        if self._closed:
            raise SliceStateError("orchestrator is closed")
        # Create the file ourselves at 0600 so the umask can never widen it.
        if not self._db_path.exists():
            descriptor = os.open(self._db_path, os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(descriptor)
        os.chmod(self._db_path, 0o600)
        connection = sqlite3.connect(
            self._db_path, timeout=5.0, isolation_level=None, check_same_thread=False
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def cas_dir(self) -> Path:
        return self._cas_dir

    @property
    def allowed_projects(self) -> frozenset[str]:
        return self._allowed_projects

    # -- signing key ------------------------------------------------------- #

    def _load_or_create_key(
        self, connection: sqlite3.Connection, *, require_configured_key: bool
    ) -> bytes:
        """Resolve the signing key; **key bytes never enter the database** (KY-1).

        The key lives in exactly one place: the keyring file beside the database
        (``0600`` inside a ``0700`` directory).  The database carries only a
        ``key_id`` and a fingerprint, which is enough to notice a swapped keyring
        and useless to anyone who reads the file.

        Order of authority:

        1. ``NEXUS_MEDIA_SLICE_SIGNING_KEY`` when configured;
        2. otherwise the keyring file, refused in production when absent (an
           ephemeral per-instance key would silently break every earlier
           passport);
        3. otherwise a freshly generated key, persisted to the keyring file.

        A legacy database that still holds ``key_hex`` is migrated first, so no
        plaintext survives the upgrade.
        """
        configured = os.getenv("NEXUS_MEDIA_SLICE_SIGNING_KEY")
        if configured:
            key = _decode_key(configured)
            self._require_matching_fingerprint(connection, key)
            self._record_key_identity(connection, key)
            return key
        production = os.getenv("NEXUS_ENV", "").strip().lower() == "production"
        keyfile = self._keyfile_path()
        if keyfile.exists():
            key = bytes.fromhex(keyfile.read_text(encoding="utf-8").strip())
            _require_key_length(key)
        elif require_configured_key or production:
            raise MediaSliceConfigurationError(
                "the media-slice keyring file is missing and "
                "NEXUS_MEDIA_SLICE_SIGNING_KEY is not configured"
            )
        else:
            key = secrets.token_bytes(32)
            self._persist_keyfile(key)
        self._require_matching_fingerprint(connection, key)
        self._record_key_identity(connection, key)
        return key

    def _require_matching_fingerprint(self, connection: sqlite3.Connection, key: bytes) -> None:
        """Refuse a key that disagrees with the identity the ledger recorded.

        A keyring restored from the wrong snapshot, a rotated file dropped in by
        hand, or a ``NEXUS_MEDIA_SLICE_SIGNING_KEY`` that does not match: all of
        those would silently re-sign the chain.  Fail closed instead.
        """
        row = connection.execute(
            "SELECT key_id, fingerprint FROM media_slice_keyring_v2 WHERE id = 1"
        ).fetchone()
        if row is None:
            return
        if str(row["fingerprint"]) != media_slice_key_fingerprint(key):
            raise MediaSliceConfigurationError(
                "the media-slice keyring does not match the fingerprint recorded in the ledger"
            )

    def _record_key_identity(self, connection: sqlite3.Connection, key: bytes) -> None:
        """Persist ``key_id`` + fingerprint only; never key bytes (KY-1)."""
        connection.execute(
            "INSERT INTO media_slice_keyring_v2 (id, key_id, fingerprint, created_at) "
            "VALUES (1, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
            (MEDIA_SLICE_KEY_ID, media_slice_key_fingerprint(key), _now()),
        )

    def _migrate_legacy_keyring(self, connection: sqlite3.Connection) -> None:
        """Move a legacy ``key_hex`` column into the keyring file, then scrub it.

        Idempotent: it does nothing once the legacy table is gone.  After the
        move the plaintext is overwritten, the WAL is truncated and the database
        is ``VACUUM``-ed, so no earlier page image can still contain the key.
        """
        legacy = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'media_slice_keyring'"
        ).fetchone()
        if legacy is None:
            return
        # The v2 identity table must exist before the migrated key can be
        # recorded; creating it here is idempotent and orders the migration
        # before the schema transaction that would otherwise create it later.
        for statement in _SCHEMA:
            if "media_slice_keyring_v2" in statement:
                connection.execute(statement)
        row = connection.execute("SELECT key_hex FROM media_slice_keyring WHERE id = 1").fetchone()
        if row is not None:
            key = bytes.fromhex(str(row["key_hex"]))
            _require_key_length(key)
            keyfile = self._keyfile_path()
            if keyfile.exists():
                existing = bytes.fromhex(keyfile.read_text(encoding="utf-8").strip())
                if existing != key:
                    raise MediaSliceConfigurationError(
                        "legacy keyring row and keyring file disagree; refusing to choose"
                    )
            else:
                self._persist_keyfile(key)
            self._record_key_identity(connection, key)
        connection.execute("DROP TABLE media_slice_keyring")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("VACUUM")

    def _keyfile_path(self) -> Path:
        return self._db_path.with_name(self._db_path.name + ".keyring")

    def _persist_keyfile(self, key: bytes) -> None:
        """Create the keyring file ``0600`` inside a ``0700`` directory, durably."""
        keyfile = self._keyfile_path()
        parent = keyfile.parent
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        descriptor = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(descriptor, key.hex().encode("ascii"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.chmod(keyfile, 0o600)
        _fsync_directory(parent)

    # -- actor directory ---------------------------------------------------- #

    def register_actor(self, actor_id: str, role: str, status: str = "ACTIVE") -> None:
        if role not in ALLOWED_ROLES:
            raise ActorNotAuthorizedError(f"role {role!r} is not permitted")
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO media_slice_actors (actor_id, role, status) VALUES (?, ?, ?) "
                "ON CONFLICT(actor_id) DO UPDATE SET role = excluded.role, "
                "status = excluded.status",
                (actor_id, role, status),
            )

    def set_actor_status(self, actor_id: str, status: str) -> None:
        with self._transaction() as connection:
            connection.execute(
                "UPDATE media_slice_actors SET status = ? WHERE actor_id = ?",
                (status, actor_id),
            )

    def _require_actor(self, connection: sqlite3.Connection, actor: SliceActor) -> str:
        """Law R31: the durable row is the authority; return its role.

        The server-bound ``role`` must agree with the row; any disagreement is an
        :class:`ActorRoleMismatchError`.  The check runs inside the caller's
        ``BEGIN IMMEDIATE`` transaction, so a concurrent revocation cannot slip
        between the read and the write it authorises.
        """
        row = connection.execute(
            "SELECT role, status FROM media_slice_actors WHERE actor_id = ?",
            (actor.actor_id,),
        ).fetchone()
        if row is None:
            raise ActorNotAuthorizedError(f"unknown actor: {actor.actor_id}")
        if str(row["status"]) != "ACTIVE":
            raise ActorNotAuthorizedError(f"actor {actor.actor_id} is not ACTIVE")
        db_role = str(row["role"])
        if db_role not in ALLOWED_ROLES:
            raise ActorNotAuthorizedError(f"actor {actor.actor_id} has no render role")
        if actor.role is not None and actor.role != db_role:
            raise ActorRoleMismatchError(
                "server-bound actor role does not match the durable actor role"
            )
        return db_role

    def _transaction(self) -> _ImmediateTransaction:
        return _ImmediateTransaction(self)

    # -- request fingerprint ------------------------------------------------ #

    def _preflight_actor(self, actor: SliceActor) -> None:
        """Fail closed on an unknown or inactive actor before any disk I/O."""
        with self._transaction() as connection:
            self._require_actor(connection, actor)

    def _compute_request_sha256(self, request: VerticalSliceRequest) -> str:
        source = require_regular_media_file(request.source_path, limits=self._limits)
        payload = {
            "project_id": request.project_id,
            "source_file_sha256": sha256_file(source),
            "rational_source_in": _fraction_text(request.source_in),
            "rational_source_out": _fraction_text(request.source_out),
            "frame_rate": _fraction_text(request.frame_rate),
            "crossfade_law": request.crossfade_law,
            "operations": list(request.operations),
            "export_profile": request.export_profile,
        }
        return hashlib.sha256(_canonical(payload)).hexdigest()

    # -- execution ---------------------------------------------------------- #

    def execute_vertical_slice(
        self,
        request: VerticalSliceRequest,
        actor: SliceActor,
        *,
        before_seal: Callable[[], None] | None = None,
    ) -> ExecutionResult:
        """Render, seal and verify one slice under the three-phase contract.

        ``before_seal`` is a fault-injection hook: it runs after the CAS bytes
        exist and before Phase 3 re-verifies the actor, so a test can prove that
        a revoked actor neither seals a passport nor leaves the claim behind.
        """
        if request.project_id not in self._allowed_projects:
            raise ProjectNotAllowedError(f"project {request.project_id!r} is not allowlisted")
        self._preflight_actor(actor)
        request_sha = self._compute_request_sha256(request)

        replay, captured_role, claim_epoch = self._claim_phase_one(request, actor, request_sha)
        if replay is not None:
            return replay

        try:
            stream = decode_media(
                request.source_path,
                limits=self._limits,
                source_in=request.source_in,
                source_out=request.source_out,
            )
            if stream.has_video and stream.frame_rate != request.frame_rate:
                raise MediaDecodeError(
                    f"source is {stream.frame_rate} fps but the request is {request.frame_rate} fps"
                )
            outcome = self._executor.execute_stack(
                stream.video_frames_rgb,
                stream.audio_samples_pcm,
                operations=request.operations,
                frame_rate=request.frame_rate,
                audio_sample_rate=stream.audio_sample_rate or 48000,
            )
            rendered_frames = _apply_crossfade(
                _to_uint8_frames(outcome.frames), request.crossfade_law
            )
            cas_path, cas_sha, _ = self._encode_to_cas(rendered_frames, outcome, request)
            report = probe_and_verify_decoded_output(
                cas_path,
                cas_sha,
                int(rendered_frames.shape[0]),
                int(rendered_frames.shape[2]),
                int(rendered_frames.shape[1]),
                request.frame_rate,
                limits=self._limits,
                reference_frames=rendered_frames,
                reference_audio=outcome.audio if outcome.audio.size else None,
                expected_audio_sample_rate=stream.audio_sample_rate or None,
            )
            if not report.verified:
                raise MediaDecodeError("independent decode of the CAS artifact did not verify")
            self._record_claim_cas(request, cas_path, cas_sha, claim_epoch)
            return self._seal_phase_three(
                request,
                actor,
                request_sha,
                report,
                stream,
                outcome,
                before_seal,
                captured_role,
                claim_epoch,
            )
        except Exception:
            self._abandon_claim(request, claim_epoch)
            self._unlink_unreferenced()
            raise

    def _migrate_claim_lease_columns(self, connection: sqlite3.Connection) -> None:
        """Add the lease columns to a claims table that predates them (LK-1).

        ``CREATE TABLE IF NOT EXISTS`` does nothing to an existing table, so a
        database written before this round would raise ``no such column`` on the
        first claim.  The default ``lease_expires_ns = 0`` makes every pre-existing
        ``IN_PROGRESS`` row immediately reclaimable, which is exactly the truth:
        nothing is known about whether that worker is alive.
        """
        present = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(media_slice_claims)").fetchall()
        }
        for column, declaration in (
            ("claim_epoch", "INTEGER NOT NULL DEFAULT 0"),
            ("lease_expires_ns", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in present:
                connection.execute(
                    f"ALTER TABLE media_slice_claims ADD COLUMN {column} {declaration}"
                )

    def _claim_lease_deadline(self) -> int:
        """Now + the configured TTL, in the nanoseconds the row stores."""
        return _lease_deadline_ns() + self._claim_ttl_s * 1_000_000_000

    def claim_ttl_s(self) -> int:
        """The lease length this instance was configured with, in seconds."""
        return self._claim_ttl_s

    def _claim_phase_one(
        self, request: VerticalSliceRequest, actor: SliceActor, request_sha: str
    ) -> tuple[ExecutionResult | None, str, int]:
        """Reserve the key, or refuse, or reclaim a lease nobody renewed (LK-1).

        Returns ``(replay, db_role, claim_epoch)``.  The epoch is the fence every
        later write to this row is conditioned on: a reclaim increments it, so the
        worker that lost the lease cannot seal a passport or delete the row the new
        owner holds.  A lease that has **not** expired is still a ``409``; the
        difference from before is that "in progress" now has a deadline.
        """
        with self._transaction() as connection:
            # The durable row is read first, inside the write lock, so a revoked or
            # downgraded actor can never reach the replay lookup below.
            db_role = self._require_actor(connection, actor)
            row = connection.execute(
                "SELECT request_sha256, status, claim_epoch, lease_expires_ns "
                "FROM media_slice_claims WHERE project_id = ? AND idempotency_key = ?",
                (request.project_id, request.idempotency_key),
            ).fetchone()
            if row is not None:
                if str(row["request_sha256"]) != request_sha:
                    raise IdempotencyConflictError("idempotency_key reused for a different request")
                if str(row["status"]) == "COMPLETED":
                    passport = self._load_passport(connection, request)
                    if passport.actor_id != actor.actor_id:
                        raise IdempotencyConflictError(
                            "idempotency_key reused by a different actor"
                        )
                    if passport.actor_role != db_role:
                        raise ActorRoleMismatchError(
                            "the actor role changed after this slice was sealed"
                        )
                    return (
                        ExecutionResult(passport=passport, report=None, replayed=True),
                        db_role,
                        int(row["claim_epoch"]),
                    )
                expires_ns = int(row["lease_expires_ns"])
                now_ns = _lease_deadline_ns()
                if expires_ns > now_ns:
                    raise SliceStateError(
                        "a render for this idempotency_key is in progress; its claim lease "
                        f"expires in {(expires_ns - now_ns) // 1_000_000} ms"
                    )
                # Expired: the previous owner is presumed dead.  Take the row over by
                # incrementing the epoch and writing a fresh deadline; the old owner's
                # epoch is now stale, so its writes are refused rather than applied.
                reclaimed_epoch = int(row["claim_epoch"]) + 1
                connection.execute(
                    "UPDATE media_slice_claims SET claim_epoch = ?, lease_expires_ns = ?, "
                    "updated_at = ? WHERE project_id = ? AND idempotency_key = ? "
                    "AND status = 'IN_PROGRESS' AND claim_epoch = ?",
                    (
                        reclaimed_epoch,
                        self._claim_lease_deadline(),
                        _now(),
                        request.project_id,
                        request.idempotency_key,
                        int(row["claim_epoch"]),
                    ),
                )
                return None, db_role, reclaimed_epoch
            now = _now()
            connection.execute(
                "INSERT INTO media_slice_claims "
                "(project_id, idempotency_key, request_sha256, status, created_at, updated_at, "
                "claim_epoch, lease_expires_ns) "
                "VALUES (?, ?, ?, 'IN_PROGRESS', ?, ?, 0, ?)",
                (
                    request.project_id,
                    request.idempotency_key,
                    request_sha,
                    now,
                    now,
                    self._claim_lease_deadline(),
                ),
            )
        return None, db_role, 0

    def _record_claim_cas(
        self, request: VerticalSliceRequest, cas_path: Path, cas_sha: str, claim_epoch: int
    ) -> None:
        """Record the CAS artifact *and* renew the lease, fenced by the epoch."""
        with self._transaction() as connection:
            cursor = connection.execute(
                "UPDATE media_slice_claims SET cas_path = ?, cas_sha256 = ?, updated_at = ?, "
                "lease_expires_ns = ? WHERE project_id = ? AND idempotency_key = ? "
                "AND claim_epoch = ? AND status = 'IN_PROGRESS'",
                (
                    str(cas_path),
                    cas_sha,
                    _now(),
                    self._claim_lease_deadline(),
                    request.project_id,
                    request.idempotency_key,
                    claim_epoch,
                ),
            )
            if cursor.rowcount != 1:
                raise ClaimEpochStaleError(
                    "this claim was reclaimed by another worker; refusing to record its CAS path"
                )

    def _abandon_claim(self, request: VerticalSliceRequest, claim_epoch: int) -> None:
        """Roll back *this* worker's claim; never the row a reclaim now owns."""
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM media_slice_claims WHERE project_id = ? AND idempotency_key = ? "
                "AND status = 'IN_PROGRESS' AND claim_epoch = ?",
                (request.project_id, request.idempotency_key, claim_epoch),
            )

    def _encode_to_cas(
        self,
        rendered_frames: np.ndarray,
        outcome: StackOutcome,
        request: VerticalSliceRequest,
    ) -> tuple[Path, str, int]:
        """Write the encoded container into CAS: fsync file, rename, fsync parent."""
        container = "avi" if request.export_profile == "lossless_avi" else "mp4"
        suffix = ".avi" if container == "avi" else ".mp4"
        temporary = self._cas_dir / f".partial-{secrets.token_hex(8)}{suffix}"
        try:
            encode_media_container(
                temporary,
                rendered_frames,
                frame_rate=request.frame_rate,
                audio_pcm=outcome.audio if outcome.audio.size else None,
                audio_sample_rate=48000,
                container=container,
            )
            descriptor = os.open(temporary, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            digest = sha256_file(temporary)
            final = self._cas_dir / f"{digest}{suffix}"
            os.replace(temporary, final)
            self._fsync_directory(self._cas_dir)
            if not _is_regular_file(os.lstat(final)):
                raise MediaDecodeError(f"CAS entry is not a regular file: {final}")
            return final, digest, int(os.lstat(final).st_size)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _seal_phase_three(
        self,
        request: VerticalSliceRequest,
        actor: SliceActor,
        request_sha: str,
        report: IndependentDecodeProbeReport,
        stream: Any,
        outcome: StackOutcome,
        before_seal: Callable[[], None] | None,
        captured_role: str,
        claim_epoch: int,
    ) -> ExecutionResult:
        if before_seal is not None:
            before_seal()
        with self._transaction() as connection:
            # Short re-verification inside the seal transaction: no media IO here.
            # The captured role is the DB role read in Phase 1; a change since then
            # (or a revocation) aborts the seal and the caller rolls the claim back.
            seal_row = connection.execute(
                "SELECT role, status FROM media_slice_actors WHERE actor_id = ?",
                (actor.actor_id,),
            ).fetchone()
            if seal_row is None:
                raise ActorNotAuthorizedError(f"unknown actor: {actor.actor_id}")
            if str(seal_row["status"]) != "ACTIVE":
                raise ActorNotAuthorizedError(f"actor {actor.actor_id} is not ACTIVE")
            db_role = str(seal_row["role"])
            if db_role not in ALLOWED_ROLES:
                raise ActorNotAuthorizedError(f"actor {actor.actor_id} has no render role")
            if db_role != captured_role:
                raise ActorRoleMismatchError("actor role changed since the run started")
            previous = connection.execute(
                "SELECT sequence, passport_sha256 FROM media_slice_passports "
                "WHERE project_id = ? ORDER BY sequence DESC LIMIT 1",
                (request.project_id,),
            ).fetchone()
            sequence = int(previous["sequence"]) + 1 if previous is not None else 1
            prev_sha = str(previous["passport_sha256"]) if previous is not None else ZERO_SHA256
            receipts = self._stage_receipts(
                request,
                request_sha,
                report,
                stream,
                outcome,
                sequence=sequence,
                prev_sha=prev_sha,
            )
            leaves = [merkle_leaf_hash(_canonical(receipt)) for receipt in receipts]
            root = merkle_root(leaves)
            passport = RealMediaArtifactPassport(
                schema=PASSPORT_SCHEMA,
                project_id=request.project_id,
                idempotency_key=request.idempotency_key,
                request_sha256=request_sha,
                actor_id=actor.actor_id,
                actor_role=db_role,
                source_file_sha256=stream.source_file_sha256,
                source_relative_path=request.source_relative_path,
                source_in=_fraction_text(request.source_in),
                source_out=_fraction_text(request.source_out),
                frame_rate=_fraction_text(request.frame_rate),
                operations=tuple(request.operations),
                crossfade_law=request.crossfade_law,
                export_profile=request.export_profile,
                frame_count=report.decoded_frame_count,
                width=report.decoded_width,
                height=report.decoded_height,
                cas_sha256=report.artifact_sha256,
                cas_byte_size=int(os.lstat(report.artifact_path).st_size),
                cas_path=report.artifact_path,
                container_format=report.container_format,
                merkle_root_hex=root.hex(),
                stage_receipts=tuple(receipts),
                sequence=sequence,
                prev_passport_sha256=prev_sha,
                psnr_db=_finite_or_none(report.psnr_db),
                ssim=_finite_or_none(report.ssim),
                delta_e_2000=_finite_or_none(report.delta_e_2000),
                lufs=_finite_or_none(report.lufs),
                true_peak_dbtp=_finite_or_none(report.true_peak_dbtp),
                bit_exact=math.isinf(report.psnr_db),
                created_at=_now(),
            )
            signature = hmac.new(
                self._signing_key, _canonical(passport.signable()), hashlib.sha256
            ).hexdigest()
            sealed = replace(passport, signature_hex=signature)
            connection.execute(
                "INSERT INTO media_slice_passports "
                "(project_id, idempotency_key, sequence, passport_json, passport_sha256, "
                "prev_passport_sha256, cas_path, cas_sha256, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    request.project_id,
                    request.idempotency_key,
                    sequence,
                    _canonical(sealed.as_dict()).decode("utf-8"),
                    sealed.sha256(),
                    prev_sha,
                    sealed.cas_path,
                    sealed.cas_sha256,
                    sealed.created_at,
                ),
            )
            cursor = connection.execute(
                "UPDATE media_slice_claims SET status = 'COMPLETED', updated_at = ?, "
                "lease_expires_ns = 0 WHERE project_id = ? AND idempotency_key = ? "
                "AND claim_epoch = ? AND status = 'IN_PROGRESS'",
                (_now(), request.project_id, request.idempotency_key, claim_epoch),
            )
            if cursor.rowcount != 1:
                # The passport insert above is rolled back with this transaction: a
                # worker whose lease was reclaimed must not seal anything at all.
                raise ClaimEpochStaleError(
                    "this claim was reclaimed by another worker; refusing to seal"
                )
        return ExecutionResult(passport=sealed, report=report, replayed=False)

    def _stage_receipts(
        self,
        request: VerticalSliceRequest,
        request_sha: str,
        report: IndependentDecodeProbeReport,
        stream: Any,
        outcome: StackOutcome,
        *,
        sequence: int,
        prev_sha: str,
    ) -> list[dict[str, object]]:
        evidence_digest = hashlib.sha256(
            _canonical(
                {
                    "operations": list(request.operations),
                    "evidence": outcome.evidence,
                }
            )
        ).hexdigest()
        return [
            {
                "stage": "ingest_probe",
                "source_file_sha256": stream.source_file_sha256,
                "source_byte_size": stream.source_byte_size,
                "container_format": stream.container_format,
            },
            {
                "stage": "plan_lock",
                "request_sha256": request_sha,
                "operations": list(request.operations),
                "crossfade_law": request.crossfade_law,
                "export_profile": request.export_profile,
            },
            {
                "stage": "decode_trim",
                "frame_count": int(stream.frame_count),
                "audio_samples": int(stream.audio_samples_pcm.shape[0]),
                "source_in": _fraction_text(request.source_in),
                "source_out": _fraction_text(request.source_out),
            },
            {
                "stage": "effect_stack_exec",
                "operations": list(request.operations),
                "evidence_digest": evidence_digest,
            },
            {
                "stage": "cas_encode_fsync",
                "cas_sha256": report.artifact_sha256,
                "cas_byte_size": int(os.lstat(report.artifact_path).st_size),
                "container_format": report.container_format,
            },
            {
                "stage": "independent_decode_verify",
                "psnr_db": _finite_or_none(report.psnr_db),
                "ssim": _finite_or_none(report.ssim),
                "delta_e_2000": _finite_or_none(report.delta_e_2000),
                "verified": report.verified,
            },
            {
                "stage": "passport_seal",
                "sequence": sequence,
                "prev_passport_sha256": prev_sha,
                "request_sha256": request_sha,
            },
        ]

    # -- verification -------------------------------------------------------- #

    def _load_passport(
        self, connection: sqlite3.Connection, request: VerticalSliceRequest
    ) -> RealMediaArtifactPassport:
        row = connection.execute(
            "SELECT passport_json FROM media_slice_passports "
            "WHERE project_id = ? AND idempotency_key = ?",
            (request.project_id, request.idempotency_key),
        ).fetchone()
        if row is None:
            raise SliceStateError("claim is COMPLETED but no passport exists")
        return RealMediaArtifactPassport.from_dict(json.loads(str(row["passport_json"])))

    def load_passport(
        self, project_id: str, idempotency_key: str
    ) -> RealMediaArtifactPassport | None:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT passport_json FROM media_slice_passports "
                "WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
        if row is None:
            return None
        return RealMediaArtifactPassport.from_dict(json.loads(str(row["passport_json"])))

    def verify_full_media_passport(
        self, project_id: str, idempotency_key: str
    ) -> FullMediaPassportAudit:
        """Audit schema, HMAC, Merkle root, chain link, CAS bytes and decode header."""
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT passport_json, passport_sha256, sequence, prev_passport_sha256 "
                "FROM media_slice_passports WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
            predecessor = None
            if row is not None and int(row["sequence"]) > 1:
                predecessor = connection.execute(
                    "SELECT passport_sha256 FROM media_slice_passports "
                    "WHERE project_id = ? AND sequence = ?",
                    (project_id, int(row["sequence"]) - 1),
                ).fetchone()
        if row is None:
            return FullMediaPassportAudit(
                valid=False,
                reason="PASSPORT_NOT_FOUND",
                reasons=("PASSPORT_NOT_FOUND",),
                passport=None,
            )
        passport = RealMediaArtifactPassport.from_dict(json.loads(str(row["passport_json"])))
        reasons: list[str] = []
        if passport.schema != PASSPORT_SCHEMA:
            reasons.append("SCHEMA_MISMATCH")
        expected_signature = hmac.new(
            self._signing_key, _canonical(passport.signable()), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected_signature, passport.signature_hex):
            reasons.append("SIGNATURE_MISMATCH")
        leaves = [merkle_leaf_hash(_canonical(receipt)) for receipt in passport.stage_receipts]
        if merkle_root(leaves).hex() != passport.merkle_root_hex:
            reasons.append("MERKLE_ROOT_MISMATCH")
        if passport.sha256() != str(row["passport_sha256"]):
            reasons.append("PASSPORT_RECORD_MISMATCH")
        if passport.prev_passport_sha256 != str(row["prev_passport_sha256"]):
            reasons.append("CHAIN_LINK_MISMATCH")
        if int(row["sequence"]) > 1:
            if (
                predecessor is None
                or str(predecessor["passport_sha256"]) != passport.prev_passport_sha256
            ):
                reasons.append("PREDECESSOR_MISSING")
        elif passport.prev_passport_sha256 != ZERO_SHA256:
            reasons.append("GENESIS_LINK_MISMATCH")
        cas_path = Path(passport.cas_path)
        try:
            info = os.lstat(cas_path)
            if (
                not _is_regular_file(info)
                or int(info.st_size) != passport.cas_byte_size
                or sha256_file(cas_path) != passport.cas_sha256
            ):
                reasons.append("CAS_ARTIFACT_CORRUPTED")
        except OSError:
            reasons.append("CAS_ARTIFACT_CORRUPTED")
        if not reasons:
            try:
                decoded = decode_media(cas_path, limits=self._limits)
            except MediaSliceError:
                reasons.append("CAS_ARTIFACT_UNREADABLE")
            else:
                if (
                    decoded.width != passport.width
                    or decoded.height != passport.height
                    or decoded.frame_count != passport.frame_count
                    or decoded.frame_rate != Fraction(passport.frame_rate)
                ):
                    reasons.append("DECODE_HEADER_MISMATCH")
        return FullMediaPassportAudit(
            valid=not reasons,
            reason=reasons[0] if reasons else None,
            reasons=tuple(reasons),
            passport=passport,
        )

    # -- revisions ----------------------------------------------------------- #

    def accept_or_reject_revision(
        self,
        project_id: str,
        idempotency_key: str,
        actor: SliceActor,
        decision: str,
        *,
        note: str = "",
    ) -> RevisionDecision:
        if decision not in DECISIONS:
            raise SliceRevisionDecisionError(f"decision must be one of {DECISIONS}")
        if project_id not in self._allowed_projects:
            raise ProjectNotAllowedError(f"project {project_id!r} is not allowlisted")
        with self._transaction() as connection:
            self._require_actor(connection, actor)
            passport_row = connection.execute(
                "SELECT 1 FROM media_slice_passports WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
            if passport_row is None:
                raise SliceRevisionDecisionError("cannot decide a slice with no passport")
            created_at = _now()
            connection.execute(
                "INSERT INTO media_slice_decisions "
                "(project_id, idempotency_key, decision, actor_id, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id, idempotency_key) DO UPDATE SET "
                "decision = excluded.decision, actor_id = excluded.actor_id, "
                "note = excluded.note, created_at = excluded.created_at",
                (project_id, idempotency_key, decision, actor.actor_id, note, created_at),
            )
        return RevisionDecision(
            project_id=project_id,
            idempotency_key=idempotency_key,
            decision=decision,
            actor_id=actor.actor_id,
            note=note,
            created_at=created_at,
        )

    def load_decision(self, project_id: str, idempotency_key: str) -> RevisionDecision | None:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM media_slice_decisions WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
        if row is None:
            return None
        return RevisionDecision(
            project_id=str(row["project_id"]),
            idempotency_key=str(row["idempotency_key"]),
            decision=str(row["decision"]),
            actor_id=str(row["actor_id"]),
            note=str(row["note"]),
            created_at=str(row["created_at"]),
        )

    # -- garbage collection --------------------------------------------------- #

    def _referenced_cas_paths(self) -> set[str]:
        with self._transaction() as connection:
            paths = {
                str(row["cas_path"])
                for row in connection.execute(
                    "SELECT cas_path FROM media_slice_passports"
                ).fetchall()
            }
            paths.update(
                str(row["cas_path"])
                for row in connection.execute(
                    "SELECT cas_path FROM media_slice_claims "
                    "WHERE status = 'IN_PROGRESS' AND cas_path IS NOT NULL"
                ).fetchall()
            )
        return paths

    def gc_unreferenced_cas_blobs(self) -> int:
        """Delete CAS files not referenced by a COMPLETED or IN_PROGRESS record."""
        referenced = {str(Path(path).resolve()) for path in self._referenced_cas_paths()}
        removed = 0
        for entry in sorted(self._cas_dir.iterdir()):
            if entry.name.startswith("."):
                continue
            try:
                info = os.lstat(entry)
            except OSError:
                continue
            if not _is_regular_file(info):
                continue
            if str(entry.resolve()) in referenced:
                continue
            entry.unlink(missing_ok=True)
            removed += 1
        if removed:
            self._fsync_directory(self._cas_dir)
        return removed

    def _unlink_unreferenced(self) -> None:
        self.gc_unreferenced_cas_blobs()


class _ImmediateTransaction:
    """``BEGIN IMMEDIATE`` around a short unit of work, always closed."""

    def __init__(self, orchestrator: RealMediaVerticalSliceOrchestrator) -> None:
        self._orchestrator = orchestrator
        self._connection: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        self._connection = self._orchestrator._connection()
        self._connection.execute("BEGIN IMMEDIATE")
        return self._connection

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        assert self._connection is not None
        try:
            if exc_type is None:
                self._connection.execute("COMMIT")
            else:
                self._connection.execute("ROLLBACK")
        finally:
            self._connection.close()
