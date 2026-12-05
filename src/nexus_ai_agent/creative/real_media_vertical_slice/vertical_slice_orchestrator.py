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

**Actor authority.** Two authorities, neither of them the request body.

*Who* is acting comes from the verified principal: the HTTP router calls
:func:`nexus_ai_agent.api.studio_workbench_api.resolve_caller_identity`, which
binds the request to the deployment's server-side actor id.  No body field and
no header can name an actor.
*Which role* comes from the durable ``media_slice_actors`` row, re-read inside
the same ``BEGIN IMMEDIATE`` that guards the claim and again inside the seal
transaction (Invariant 17).  An inactive or missing row is refused
(:class:`ActorNotAuthorizedError`, HTTP 403); a row whose role disagrees with a
role an in-process caller asserted is an :class:`ActorRoleMismatchError`
(HTTP 403).  The role written into the passport and into a revision decision
always comes from the row.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import stat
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

#: Current passport schema.  ``v2`` added ``source_ref``: the caller's input
#: path *relative to the authorized root* (never an absolute server path).
PASSPORT_SCHEMA: Final[str] = "nexus.media_slice.passport.v2"
#: Earlier schemas still verify against their original signed payload shape.
LEGACY_PASSPORT_SCHEMAS: Final[tuple[str, ...]] = ("nexus.media_slice.passport.v1",)
ZERO_SHA256: Final[str] = "0" * 64
#: Domain-separation label for the key fingerprint kept in the database.  The
#: database never holds key material — only this HMAC over a fixed label.
KEY_FINGERPRINT_LABEL: Final[bytes] = b"nexus-media-slice-key-id-v1"
#: The fixed code a deployment sees when its keyring file is gone.
KEYRING_MISSING_CODE: Final[str] = "MEDIA_SLICE_KEYRING_MISSING"
#: Modes every durable artefact of this store must have.
_FILE_MODE: Final[int] = 0o600
_DIR_MODE: Final[int] = 0o700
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


class SliceRevisionDecisionError(MediaSliceError):
    """A revision decision is invalid for the current passport state."""


# --------------------------------------------------------------------------- #
# Requests, actors and results
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SliceActor:
    """The authenticated Law R31 actor bound to an operation.

    ``actor_id`` is *not* chosen by the HTTP caller: the router derives it from
    the verified principal (:func:`nexus_ai_agent.api.studio_workbench_api.resolve_caller_identity`)
    and never from the request body or a header.  The effective role is always
    the durable ``media_slice_actors`` row.

    ``role`` exists only for in-process callers (benchmarks, tests, the Studio
    workbench) that already know the role they expect.  When it is ``None`` the
    durable row alone decides; when it is set it must agree with the row or the
    operation is refused with :class:`ActorRoleMismatchError`.  There is no
    header field at all: ``X-Studio-Caller-Role`` is ignored on this surface.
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
    #: The caller's own path, relative to the deployment's authorized input
    #: root.  The engine never sees, and never records, the absolute server path
    #: of the staged copy it actually decodes.
    source_ref: str = ""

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
    #: The input path relative to the authorized root (schema ``v2`` only).
    source_ref: str = ""

    def signed_shape(self) -> str:
        """The schema whose signed payload this passport uses.

        ``v1`` passports predate ``source_ref``, so their signature covers one
        field fewer.  Dispatching on the *recorded* schema keeps every passport
        sealed before this change verifiable instead of silently invalid.
        """
        return "v2" if self.schema not in LEGACY_PASSPORT_SCHEMAS else "v1"

    def signable(self) -> dict[str, object]:
        """Every signed field, in a deterministic order, without the signature."""
        payload: dict[str, object] = {
            "schema": self.schema,
            "project_id": self.project_id,
            "idempotency_key": self.idempotency_key,
            "request_sha256": self.request_sha256,
            "actor_id": self.actor_id,
            "actor_role": self.actor_role,
            "source_file_sha256": self.source_file_sha256,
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
        if self.signed_shape() == "v2":
            payload["source_ref"] = self.source_ref
        return payload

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
            source_ref=str(data.get("source_ref", "")),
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


def _decode_key(configured: str) -> bytes:
    text = configured.strip()
    try:
        key = bytes.fromhex(text)
    except ValueError:
        key = text.encode("utf-8")
    _require_key_length(key)
    return key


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
    CREATE TABLE IF NOT EXISTS media_slice_keyring (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        key_id TEXT NOT NULL,
        fingerprint_hex TEXT NOT NULL,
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
        self._needs_plaintext_purge = False
        self._lock_down_directory()
        self._precreate_database_file()
        connection = self._connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                connection.execute(statement)
            self._signing_key = self._load_or_create_key(
                connection, require_configured_key=require_configured_key
            )
            connection.execute("COMMIT")
        finally:
            connection.close()
        if self._needs_plaintext_purge:
            self._purge_plaintext()
        self._lock_down_files()

    # -- lifecycle --------------------------------------------------------- #

    def __enter__(self) -> RealMediaVerticalSliceOrchestrator:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._closed = True

    def _connection(self) -> sqlite3.Connection:
        if self._closed:
            raise SliceStateError("orchestrator is closed")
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

    def _purge_plaintext(self) -> None:
        """Truncate the WAL and VACUUM so no legacy key plaintext survives on disk.

        Runs *outside* any transaction, after the migration commit.  Both steps
        are required: the checkpoint rewrites ``-wal``, and the VACUUM rebuilds
        the main file so the dropped column's bytes are not left in a free page.
        """
        connection = sqlite3.connect(self._db_path, isolation_level=None)
        try:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("VACUUM")
        finally:
            connection.close()
        self._needs_plaintext_purge = False

    def _lock_down_directory(self) -> None:
        """The store's directory is owner-only: a path component cannot be read."""
        try:
            os.chmod(self._db_path.parent, _DIR_MODE)
        except OSError:  # pragma: no cover - a pre-existing shared directory
            pass

    def _lock_down_files(self) -> None:
        """``0600`` on the database and on the WAL/SHM siblings SQLite creates.

        SQLite creates ``-wal`` and ``-shm`` lazily with the process umask, so
        they are narrowed after every commit, not once at open.
        """
        for suffix in ("", "-wal", "-shm"):
            target = self._db_path.with_name(self._db_path.name + suffix)
            try:
                if target.exists():
                    os.chmod(target, _FILE_MODE)
            except OSError:  # pragma: no cover - transient WAL rotation
                continue

    def _precreate_database_file(self) -> None:
        """Create the database with ``0600`` *before* SQLite opens it."""
        if self._db_path.exists():
            return
        try:
            descriptor = os.open(self._db_path, os.O_CREAT | os.O_RDWR, _FILE_MODE)
        except OSError:  # pragma: no cover - read-only parent, fail later on open
            return
        os.close(descriptor)
        try:
            os.chmod(self._db_path, _FILE_MODE)
        except OSError:  # pragma: no cover - platform dependent
            pass

    def _keyfile_path(self) -> Path:
        return self._db_path.with_name(self._db_path.name + ".keyring")

    def _persist_keyfile(self, key: bytes) -> None:
        """Write the key to the keyring file: ``0600``, fsync, replace, dir fsync."""
        keyfile = self._keyfile_path()
        staging = keyfile.with_name(keyfile.name + ".tmp")
        descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _FILE_MODE)
        try:
            os.write(descriptor, key.hex().encode("ascii"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.chmod(staging, _FILE_MODE)
        os.replace(staging, keyfile)
        directory = os.open(keyfile.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _read_keyfile(self) -> bytes | None:
        keyfile = self._keyfile_path()
        if not keyfile.exists():
            return None
        key = bytes.fromhex(keyfile.read_text(encoding="utf-8").strip())
        _require_key_length(key)
        return key

    @staticmethod
    def _fingerprint(key: bytes) -> str:
        """64 hex: HMAC-SHA256(key, label).  The only key-derived value stored."""
        return hmac.new(key, KEY_FINGERPRINT_LABEL, hashlib.sha256).hexdigest()

    @staticmethod
    def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
        return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}

    def _legacy_key_hex(self, connection: sqlite3.Connection) -> str | None:
        """The pre-KY-1 plaintext key, when this database still carries one."""
        if "key_hex" not in self._table_columns(connection, "media_slice_keyring"):
            return None
        row = connection.execute("SELECT key_hex FROM media_slice_keyring WHERE id = 1").fetchone()
        return None if row is None else str(row["key_hex"])

    def _stored_fingerprint(self, connection: sqlite3.Connection) -> str | None:
        if "fingerprint_hex" not in self._table_columns(connection, "media_slice_keyring"):
            return None
        row = connection.execute(
            "SELECT fingerprint_hex FROM media_slice_keyring WHERE id = 1"
        ).fetchone()
        return None if row is None else str(row["fingerprint_hex"])

    def _store_fingerprint(self, connection: sqlite3.Connection, key: bytes) -> None:
        """Write the fingerprint row and erase any legacy plaintext for good."""
        columns = self._table_columns(connection, "media_slice_keyring")
        fingerprint = self._fingerprint(key)
        migrated = False
        if "key_hex" in columns:
            # Legacy table: rebuild it so the plaintext column no longer exists.
            connection.execute("DROP TABLE media_slice_keyring")
            connection.execute(_SCHEMA[3])
            migrated = True
        else:
            stored = self._stored_fingerprint(connection)
            if stored is not None and stored != fingerprint:
                raise MediaSliceConfigurationError(
                    "the signing key does not match the fingerprint in the database"
                )
        connection.execute(
            "INSERT INTO media_slice_keyring (id, key_id, fingerprint_hex, created_at) "
            "VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET key_id = excluded.key_id, "
            "fingerprint_hex = excluded.fingerprint_hex",
            (fingerprint[:16], fingerprint, _now()),
        )
        if migrated:
            # The checkpoint and VACUUM cannot run inside the open write
            # transaction; ``__init__`` performs them right after the commit.
            self._needs_plaintext_purge = True

    def _load_or_create_key(
        self, connection: sqlite3.Connection, *, require_configured_key: bool
    ) -> bytes:
        """Resolve the signing key: environment, then keyring file, then generate.

        The database participates only through a *fingerprint*: key bytes are
        never written to it (defect KY-1).  A legacy row that still holds
        ``key_hex`` is migrated in place and the plaintext is then erased from
        the table *and* from the write-ahead log.
        """
        configured = os.getenv("NEXUS_MEDIA_SLICE_SIGNING_KEY")
        if configured:
            return _decode_key(configured)
        production = os.getenv("NEXUS_ENV", "").strip().lower() == "production"
        if require_configured_key or production:
            raise MediaSliceConfigurationError(
                "NEXUS_MEDIA_SLICE_SIGNING_KEY must be configured when "
                "require_configured_key=True or NEXUS_ENV=production"
            )
        legacy = self._legacy_key_hex(connection)
        stored = self._stored_fingerprint(connection)
        key = self._read_keyfile()
        if key is None:
            if legacy is None and stored is not None:
                # The ledger can no longer be verified: refuse rather than mint a
                # new key that would silently invalidate every sealed passport.
                raise MediaSliceConfigurationError(
                    f"{KEYRING_MISSING_CODE}: the keyring file is missing but the "
                    "database holds passports signed with it"
                )
            key = bytes.fromhex(legacy) if legacy is not None else secrets.token_bytes(32)
            _require_key_length(key)
            self._persist_keyfile(key)
        if legacy is not None and legacy != key.hex():
            raise MediaSliceConfigurationError(
                "the legacy keyring row disagrees with the keyring file"
            )
        self._store_fingerprint(connection, key)
        self._lock_down_files()
        return key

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

        A role an in-process caller asserted must agree with the row; a
        disagreement is an :class:`ActorRoleMismatchError`.  The HTTP surface
        asserts no role at all, so there the row alone decides.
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
            raise ActorRoleMismatchError("claimed actor role does not match the durable actor role")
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
            "source_ref": request.source_ref,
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

        replay, captured_role = self._claim_phase_one(request, actor, request_sha)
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
            self._record_claim_cas(request, cas_path, cas_sha)
            return self._seal_phase_three(
                request, actor, request_sha, report, stream, outcome, before_seal, captured_role
            )
        except Exception:
            self._abandon_claim(request)
            self._unlink_unreferenced()
            raise

    def _claim_phase_one(
        self, request: VerticalSliceRequest, actor: SliceActor, request_sha: str
    ) -> tuple[ExecutionResult | None, str]:
        with self._transaction() as connection:
            # The durable row is read first, inside the write lock, so a revoked or
            # downgraded actor can never reach the replay lookup below.
            db_role = self._require_actor(connection, actor)
            row = connection.execute(
                "SELECT request_sha256, status FROM media_slice_claims "
                "WHERE project_id = ? AND idempotency_key = ?",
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
                    )
                raise SliceStateError("a render for this idempotency_key is in progress")
            now = _now()
            connection.execute(
                "INSERT INTO media_slice_claims "
                "(project_id, idempotency_key, request_sha256, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'IN_PROGRESS', ?, ?)",
                (request.project_id, request.idempotency_key, request_sha, now, now),
            )
        return None, db_role

    def _record_claim_cas(
        self, request: VerticalSliceRequest, cas_path: Path, cas_sha: str
    ) -> None:
        with self._transaction() as connection:
            connection.execute(
                "UPDATE media_slice_claims SET cas_path = ?, cas_sha256 = ?, updated_at = ? "
                "WHERE project_id = ? AND idempotency_key = ?",
                (str(cas_path), cas_sha, _now(), request.project_id, request.idempotency_key),
            )

    def _abandon_claim(self, request: VerticalSliceRequest) -> None:
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM media_slice_claims WHERE project_id = ? AND idempotency_key = ? "
                "AND status = 'IN_PROGRESS'",
                (request.project_id, request.idempotency_key),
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
                source_ref=request.source_ref,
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
            connection.execute(
                "UPDATE media_slice_claims SET status = 'COMPLETED', updated_at = ? "
                "WHERE project_id = ? AND idempotency_key = ?",
                (_now(), request.project_id, request.idempotency_key),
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
        if passport.schema != PASSPORT_SCHEMA and passport.schema not in LEGACY_PASSPORT_SCHEMAS:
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
            if exc_type is None:
                self._orchestrator._lock_down_files()
