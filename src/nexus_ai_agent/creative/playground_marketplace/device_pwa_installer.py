"""Wave 2: Device-Side Mobile PWA Resource Pack Installer (OPFS + IndexedDB + Range Resume).

Implements:
* ``DevicePackInstallState`` & ``VALID_DEVICE_PACK_TRANSITIONS``: fail-closed
  9-state lifecycle state machine.
* ``PubgStyleDeviceResourceGate``: zero-write fresh-device gate inspection
  distinguishing mandatory ``core_appearance_essential_v1`` vs optional category
  packs, reporting network bytes, seed hydration bytes, CAS reuse, and quota.
* ``DevicePwaPackInstaller``: SQLite WAL (``PRAGMA journal_mode=WAL;
  synchronous=FULL; foreign_keys=ON; busy_timeout=5000``) + ``BEGIN IMMEDIATE``
  transactional state engine backed by an isolated simulated OPFS tree
  (``opfs_root/{cas,parts,staging,active,quarantine}/``), pre-flight quota gate,
  HTTP 206 byte-range resumable downloads, RFC 6962 Merkle + signature checks,
  corrupt-byte quarantine that leaves any prior ``ACTIVE`` version untouched,
  and render-lease-pinned CAS garbage collection.
* ``validate_pwa_client_js_contract``: static lexical/structural contract verifier
  for ``src/nexus_ai_agent/web/static/js/studio_resource_pack_pwa_client.js``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
    AppearanceMarketplaceCatalog,
    CatalogSignatureError,
    HttpRangeSliceStreamer,
    SignedAppearancePackBundle,
    verify_merkle_inclusion_proof,
)

__all__ = [
    "CORE_MANDATORY_PACK_ID",
    "DEFAULT_PWA_CLIENT_JS_PATH",
    "VALID_DEVICE_PACK_TRANSITIONS",
    "ActiveRenderLeaseError",
    "CorruptPackError",
    "DeviceInstallerError",
    "DevicePackInstallRecord",
    "DevicePackInstallState",
    "DevicePwaPackInstaller",
    "DeviceQuotaExceededError",
    "DeviceRenderLease",
    "DeviceResourceGateReport",
    "DownloadProgressReport",
    "GarbageCollectionReport",
    "InvalidPackStateTransitionError",
    "PubgStyleDeviceResourceGate",
    "PwaClientJsValidationReport",
    "assert_valid_pack_transition",
    "compare_semver",
    "validate_pwa_client_js_contract",
]

CORE_MANDATORY_PACK_ID: Final[str] = "core_appearance_essential_v1"
DEFAULT_PWA_CLIENT_JS_PATH: Final[Path] = (
    Path(__file__).resolve().parents[2]
    / "web"
    / "static"
    / "js"
    / "studio_resource_pack_pwa_client.js"
)
_SEMVER_PARSE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)


# --------------------------------------------------------------------------- #
# Errors & State Machine
# --------------------------------------------------------------------------- #


class DeviceInstallerError(RuntimeError):
    """Base typed error for device-side OPFS/IndexedDB pack installation."""


class InvalidPackStateTransitionError(DeviceInstallerError):
    """Raised when a pack attempts a transition outside VALID_DEVICE_PACK_TRANSITIONS."""


class DeviceQuotaExceededError(DeviceInstallerError):
    """Raised on pre-flight quota exhaustion before writing 1 byte to OPFS."""


class CorruptPackError(DeviceInstallerError):
    """Raised when SHA-256, RFC 6962 Merkle proof, or manifest signature fails."""


class ActiveRenderLeaseError(DeviceInstallerError):
    """Raised when attempting to uninstall or evict a pack pinned by an active render lease."""


class DevicePackInstallState(str, Enum):
    NOT_INSTALLED = "NOT_INSTALLED"
    PLANNED = "PLANNED"
    DOWNLOADING = "DOWNLOADING"
    VERIFYING = "VERIFYING"
    INSTALLED = "INSTALLED"
    ACTIVE = "ACTIVE"
    FAILED = "FAILED"
    CORRUPT = "CORRUPT"
    UPDATE_AVAILABLE = "UPDATE_AVAILABLE"


VALID_DEVICE_PACK_TRANSITIONS: Final[
    Mapping[DevicePackInstallState, frozenset[DevicePackInstallState]]
] = MappingProxyType(
    {
        DevicePackInstallState.NOT_INSTALLED: frozenset({DevicePackInstallState.PLANNED}),
        DevicePackInstallState.PLANNED: frozenset(
            {DevicePackInstallState.DOWNLOADING, DevicePackInstallState.FAILED}
        ),
        DevicePackInstallState.DOWNLOADING: frozenset(
            {
                DevicePackInstallState.DOWNLOADING,
                DevicePackInstallState.VERIFYING,
                DevicePackInstallState.FAILED,
                DevicePackInstallState.CORRUPT,
            }
        ),
        DevicePackInstallState.VERIFYING: frozenset(
            {
                DevicePackInstallState.INSTALLED,
                DevicePackInstallState.CORRUPT,
                DevicePackInstallState.FAILED,
            }
        ),
        DevicePackInstallState.INSTALLED: frozenset(
            {DevicePackInstallState.ACTIVE, DevicePackInstallState.FAILED}
        ),
        DevicePackInstallState.ACTIVE: frozenset(
            {DevicePackInstallState.UPDATE_AVAILABLE, DevicePackInstallState.NOT_INSTALLED}
        ),
        DevicePackInstallState.UPDATE_AVAILABLE: frozenset(
            {DevicePackInstallState.PLANNED, DevicePackInstallState.ACTIVE}
        ),
        DevicePackInstallState.FAILED: frozenset(
            {DevicePackInstallState.PLANNED, DevicePackInstallState.NOT_INSTALLED}
        ),
        DevicePackInstallState.CORRUPT: frozenset(
            {DevicePackInstallState.PLANNED, DevicePackInstallState.NOT_INSTALLED}
        ),
    }
)


def assert_valid_pack_transition(
    current: DevicePackInstallState, target: DevicePackInstallState
) -> None:
    """Fail-closed state machine transition guard."""
    if not isinstance(current, DevicePackInstallState) or not isinstance(
        target, DevicePackInstallState
    ):
        raise InvalidPackStateTransitionError(
            f"States must be DevicePackInstallState enums, got {current!r} -> {target!r}"
        )
    allowed = VALID_DEVICE_PACK_TRANSITIONS[current]
    if target not in allowed:
        raise InvalidPackStateTransitionError(
            f"Illegal pack transition {current.value} -> {target.value}"
        )


def compare_semver(version_a: str, version_b: str) -> int:
    """Compare strict MAJOR.MINOR.PATCH versions, returning -1, 0, or +1."""
    ma = _SEMVER_PARSE_RE.fullmatch(version_a)
    mb = _SEMVER_PARSE_RE.fullmatch(version_b)
    if ma is None or mb is None:
        raise ValueError(f"Invalid semver comparison: {version_a!r} vs {version_b!r}")
    ta = (int(ma.group(1)), int(ma.group(2)), int(ma.group(3)))
    tb = (int(mb.group(1)), int(mb.group(2)), int(mb.group(3)))
    if ta < tb:
        return -1
    if ta > tb:
        return 1
    return 0


# --------------------------------------------------------------------------- #
# Immutable Receipts & Reports
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DevicePackInstallRecord:
    pack_id: str
    version: str
    state: DevicePackInstallState
    merkle_root: str
    installed_bytes: int
    failure_reason: str | None
    updated_at_epoch_s: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "version": self.version,
            "state": self.state.value,
            "merkle_root": self.merkle_root,
            "installed_bytes": self.installed_bytes,
            "failure_reason": self.failure_reason,
            "updated_at_epoch_s": self.updated_at_epoch_s,
        }


@dataclass(frozen=True)
class DeviceResourceGateReport:
    gate_status: str
    core_pack_id: str
    active_core_version: str | None
    required_core_version: str
    optional_pack_states: Mapping[str, str]
    network_download_bytes: int
    local_seed_hydration_bytes: int
    reusable_cas_bytes: int
    used_storage_bytes: int
    quota_limit_bytes: int
    available_quota_bytes: int

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "optional_pack_states", MappingProxyType(dict(self.optional_pack_states))
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_status": self.gate_status,
            "core_pack_id": self.core_pack_id,
            "active_core_version": self.active_core_version,
            "required_core_version": self.required_core_version,
            "optional_pack_states": dict(self.optional_pack_states),
            "network_download_bytes": self.network_download_bytes,
            "local_seed_hydration_bytes": self.local_seed_hydration_bytes,
            "reusable_cas_bytes": self.reusable_cas_bytes,
            "used_storage_bytes": self.used_storage_bytes,
            "quota_limit_bytes": self.quota_limit_bytes,
            "available_quota_bytes": self.available_quota_bytes,
        }


@dataclass(frozen=True)
class DownloadProgressReport:
    pack_id: str
    version: str
    state: DevicePackInstallState
    chunks_fetched_this_call: int
    bytes_fetched_this_call: int
    total_persisted_bytes: int
    total_pack_bytes: int
    range_headers_requested: tuple[str, ...]
    interrupted: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "version": self.version,
            "state": self.state.value,
            "chunks_fetched_this_call": self.chunks_fetched_this_call,
            "bytes_fetched_this_call": self.bytes_fetched_this_call,
            "total_persisted_bytes": self.total_persisted_bytes,
            "total_pack_bytes": self.total_pack_bytes,
            "range_headers_requested": list(self.range_headers_requested),
            "interrupted": self.interrupted,
        }


@dataclass(frozen=True)
class DeviceRenderLease:
    lease_id: str
    pack_id: str
    version: str
    lease_owner: str
    acquired_at_epoch_s: int
    expires_at_epoch_s: int


@dataclass(frozen=True)
class GarbageCollectionReport:
    reclaimed_bytes: int
    deleted_hashes: tuple[str, ...]
    retained_hashes: tuple[str, ...]


# --------------------------------------------------------------------------- #
# Safe O_NOFOLLOW File Helpers
# --------------------------------------------------------------------------- #


def _write_bytes_nofollow(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise DeviceInstallerError(f"Refusing symlink target write: {path}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=True) as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        if fd != -1:
            os.close(fd)


def _append_bytes_at_offset_nofollow(path: Path, offset: int, chunk: bytes) -> None:
    if path.is_symlink():
        raise DeviceInstallerError(f"Refusing symlink part write: {path}")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "r+b", closefd=True) as handle:
            fd = -1
            handle.seek(0, os.SEEK_END)
            current_size = handle.tell()
            if current_size != offset:
                handle.truncate(offset)
            handle.seek(offset)
            handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        if fd != -1:
            os.close(fd)


def _read_bytes_nofollow(path: Path) -> bytes:
    if path.is_symlink():
        raise CorruptPackError(f"Symlink detected in OPFS storage: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        with os.fdopen(fd, "rb", closefd=True) as handle:
            fd = -1
            return handle.read()
    finally:
        if fd != -1:
            os.close(fd)


def _compute_dir_usage_readonly(root: Path) -> int:
    if not root.exists():
        return 0
    total = 0
    for child in root.rglob("*"):
        if child.is_file() and not child.is_symlink():
            total += child.stat().st_size
    return total


# --------------------------------------------------------------------------- #
# PUBG-Style Zero-Write Device Gate Inspector
# --------------------------------------------------------------------------- #


class PubgStyleDeviceResourceGate:
    """Zero-write device gate inspector for mandatory Core vs optional Appearance packs."""

    def __init__(
        self,
        *,
        device_root: Path,
        catalog: AppearanceMarketplaceCatalog,
        quota_limit_bytes: int,
        min_core_version: str = "1.0.0",
    ) -> None:
        if isinstance(quota_limit_bytes, bool) or quota_limit_bytes <= 0:
            raise DeviceInstallerError("quota_limit_bytes must be a positive integer")
        self._device_root = Path(device_root)
        self._catalog = catalog
        self._quota_limit_bytes = quota_limit_bytes
        self._min_core_version = min_core_version

    def inspect_device_gate(self) -> DeviceResourceGateReport:
        """Inspect device installation state WITHOUT creating or mutating 1 byte on disk."""
        db_path = self._device_root / "device_opfs_index.sqlite3"
        opfs_root = self._device_root / "opfs_root"
        cas_dir = opfs_root / "cas"

        active_versions: dict[str, str] = {}
        pack_states: dict[str, str] = {}
        if db_path.is_file() and not db_path.is_symlink():
            uri = f"file:{db_path.as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            try:
                rows = conn.execute(
                    "SELECT pack_id, active_version FROM device_active_packs"
                ).fetchall()
                for pid, ver in rows:
                    active_versions[str(pid)] = str(ver)
                state_rows = conn.execute(
                    "SELECT pack_id, version, state FROM device_pack_versions"
                ).fetchall()
                for pid, ver, st in state_rows:
                    if str(pid) in active_versions and active_versions[str(pid)] == str(ver):
                        pack_states[str(pid)] = str(st)
                    elif str(pid) not in pack_states:
                        pack_states[str(pid)] = str(st)
            finally:
                conn.close()

        core_bundle = self._catalog.get_pack(CORE_MANDATORY_PACK_ID)
        required_ver = (
            core_bundle.version
            if compare_semver(core_bundle.version, self._min_core_version) >= 0
            else self._min_core_version
        )
        active_core_ver = active_versions.get(CORE_MANDATORY_PACK_ID)

        if active_core_ver is None:
            gate_status = "INSTALL_REQUIRED"
        elif compare_semver(active_core_ver, required_ver) < 0:
            gate_status = "UPDATE_REQUIRED"
        else:
            gate_status = "READY"

        existing_cas_hashes: set[str] = set()
        if cas_dir.is_dir() and not cas_dir.is_symlink():
            for item in cas_dir.iterdir():
                if item.is_file() and not item.is_symlink():
                    existing_cas_hashes.add(item.name)

        reusable_cas_bytes = 0
        network_download_bytes = 0
        local_seed_hydration_bytes = 0
        if gate_status != "READY":
            for asset in core_bundle.assets:
                if asset.content_hash in existing_cas_hashes:
                    reusable_cas_bytes += asset.size_bytes
                else:
                    network_download_bytes += asset.size_bytes
                    local_seed_hydration_bytes += asset.size_bytes

        optional_states: dict[str, str] = {}
        for bundle in self._catalog.list_packs():
            if bundle.pack_id == CORE_MANDATORY_PACK_ID:
                continue
            if bundle.pack_id in active_versions:
                act_v = active_versions[bundle.pack_id]
                if compare_semver(act_v, bundle.version) < 0:
                    optional_states[bundle.pack_id] = DevicePackInstallState.UPDATE_AVAILABLE.value
                else:
                    optional_states[bundle.pack_id] = DevicePackInstallState.ACTIVE.value
            else:
                optional_states[bundle.pack_id] = pack_states.get(
                    bundle.pack_id, DevicePackInstallState.NOT_INSTALLED.value
                )

        used_bytes = _compute_dir_usage_readonly(opfs_root)
        available_bytes = max(0, self._quota_limit_bytes - used_bytes)

        return DeviceResourceGateReport(
            gate_status=gate_status,
            core_pack_id=CORE_MANDATORY_PACK_ID,
            active_core_version=active_core_ver,
            required_core_version=required_ver,
            optional_pack_states=optional_states,
            network_download_bytes=network_download_bytes,
            local_seed_hydration_bytes=local_seed_hydration_bytes,
            reusable_cas_bytes=reusable_cas_bytes,
            used_storage_bytes=used_bytes,
            quota_limit_bytes=self._quota_limit_bytes,
            available_quota_bytes=available_bytes,
        )


# --------------------------------------------------------------------------- #
# SQLite WAL + Simulated OPFS Device Installer Engine
# --------------------------------------------------------------------------- #

_INSTALLER_SCHEMA_SQL: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS device_pack_versions (
        pack_id TEXT NOT NULL,
        version TEXT NOT NULL,
        state TEXT NOT NULL,
        merkle_root TEXT NOT NULL,
        installed_bytes INTEGER NOT NULL,
        failure_reason TEXT,
        updated_at_epoch_s INTEGER NOT NULL,
        PRIMARY KEY (pack_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS device_active_packs (
        pack_id TEXT PRIMARY KEY,
        active_version TEXT NOT NULL,
        activated_at_epoch_s INTEGER NOT NULL,
        FOREIGN KEY (pack_id, active_version)
            REFERENCES device_pack_versions (pack_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS device_asset_progress (
        pack_id TEXT NOT NULL,
        version TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        total_bytes INTEGER NOT NULL,
        downloaded_offset INTEGER NOT NULL,
        PRIMARY KEY (pack_id, version, asset_id),
        FOREIGN KEY (pack_id, version)
            REFERENCES device_pack_versions (pack_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS device_cas_refs (
        pack_id TEXT NOT NULL,
        version TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        PRIMARY KEY (pack_id, version, asset_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS device_render_leases (
        lease_id TEXT PRIMARY KEY,
        pack_id TEXT NOT NULL,
        version TEXT NOT NULL,
        lease_owner TEXT NOT NULL,
        acquired_at_epoch_s INTEGER NOT NULL,
        expires_at_epoch_s INTEGER NOT NULL
    )
    """,
)


class DevicePwaPackInstaller:
    """Deterministic SQLite WAL + OPFS device installer with range resume & CAS leases."""

    def __init__(
        self,
        *,
        device_root: Path,
        catalog: AppearanceMarketplaceCatalog,
        streamer: HttpRangeSliceStreamer | None = None,
        quota_limit_bytes: int = 64 * 1024 * 1024,
        safety_margin_bytes: int = 4096,
    ) -> None:
        if isinstance(quota_limit_bytes, bool) or quota_limit_bytes <= 0:
            raise DeviceInstallerError("quota_limit_bytes must be a positive int")
        if isinstance(safety_margin_bytes, bool) or safety_margin_bytes < 0:
            raise DeviceInstallerError("safety_margin_bytes must be a non-negative int")
        self._device_root = Path(device_root)
        self._catalog = catalog
        self._streamer = streamer if streamer is not None else HttpRangeSliceStreamer(catalog)
        self._quota_limit_bytes = quota_limit_bytes
        self._safety_margin_bytes = safety_margin_bytes

        self._opfs_root = self._device_root / "opfs_root"
        self._cas_dir = self._opfs_root / "cas"
        self._parts_dir = self._opfs_root / "parts"
        self._staging_dir = self._opfs_root / "staging"
        self._active_dir = self._opfs_root / "active"
        self._quarantine_dir = self._opfs_root / "quarantine"
        for sub in (
            self._cas_dir,
            self._parts_dir,
            self._staging_dir,
            self._active_dir,
            self._quarantine_dir,
        ):
            sub.mkdir(parents=True, exist_ok=True)

        self._db_path = self._device_root / "device_opfs_index.sqlite3"
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self._db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._init_schema()

    def _configure_pragmas(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def _init_schema(self) -> None:
        with self._immediate_tx():
            for ddl in _INSTALLER_SCHEMA_SQL:
                self._conn.execute(ddl)

    def _ensure_open(self) -> None:
        if self._closed:
            raise DeviceInstallerError("DevicePwaPackInstaller SQLite connection is closed")

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        self._ensure_open()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> DevicePwaPackInstaller:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    @property
    def opfs_root(self) -> Path:
        return self._opfs_root

    @property
    def cas_dir(self) -> Path:
        return self._cas_dir

    @property
    def parts_dir(self) -> Path:
        return self._parts_dir

    @property
    def quarantine_dir(self) -> Path:
        return self._quarantine_dir

    @property
    def quota_limit_bytes(self) -> int:
        return self._quota_limit_bytes

    @property
    def catalog(self) -> AppearanceMarketplaceCatalog:
        return self._catalog

    def used_opfs_bytes(self) -> int:
        return _compute_dir_usage_readonly(self._opfs_root)

    def part_file_path(self, pack_id: str, version: str, asset_id: str) -> Path:
        return self._parts_dir / f"{pack_id}_{version}_{asset_id}.part"

    def get_pack_version_record(self, pack_id: str, version: str) -> DevicePackInstallRecord | None:
        self._ensure_open()
        with self._lock:
            row = self._conn.execute(
                "SELECT pack_id, version, state, merkle_root, installed_bytes,"
                " failure_reason, updated_at_epoch_s"
                " FROM device_pack_versions WHERE pack_id = ? AND version = ?",
                (pack_id, version),
            ).fetchone()
        if row is None:
            return None
        return DevicePackInstallRecord(
            pack_id=str(row["pack_id"]),
            version=str(row["version"]),
            state=DevicePackInstallState(str(row["state"])),
            merkle_root=str(row["merkle_root"]),
            installed_bytes=int(row["installed_bytes"]),
            failure_reason=(None if row["failure_reason"] is None else str(row["failure_reason"])),
            updated_at_epoch_s=int(row["updated_at_epoch_s"]),
        )

    def get_active_pack_record(self, pack_id: str) -> DevicePackInstallRecord | None:
        self._ensure_open()
        with self._lock:
            row = self._conn.execute(
                "SELECT active_version FROM device_active_packs WHERE pack_id = ?",
                (pack_id,),
            ).fetchone()
        if row is None:
            return None
        return self.get_pack_version_record(pack_id, str(row["active_version"]))

    def list_active_packs(self) -> tuple[DevicePackInstallRecord, ...]:
        self._ensure_open()
        with self._lock:
            rows = self._conn.execute(
                "SELECT pack_id, active_version FROM device_active_packs ORDER BY pack_id"
            ).fetchall()
        out: list[DevicePackInstallRecord] = []
        for row in rows:
            rec = self.get_pack_version_record(str(row["pack_id"]), str(row["active_version"]))
            if rec is not None and rec.state is DevicePackInstallState.ACTIVE:
                out.append(rec)
        return tuple(out)

    def _transition_pack_version_tx(
        self,
        conn: sqlite3.Connection,
        *,
        pack_id: str,
        version: str,
        merkle_root: str,
        target_state: DevicePackInstallState,
        installed_bytes: int,
        failure_reason: str | None = None,
        now_epoch_s: int | None = None,
    ) -> DevicePackInstallState:
        now_ts = int(time.time()) if now_epoch_s is None else now_epoch_s
        existing = conn.execute(
            "SELECT state FROM device_pack_versions WHERE pack_id = ? AND version = ?",
            (pack_id, version),
        ).fetchone()
        current_state = (
            DevicePackInstallState.NOT_INSTALLED
            if existing is None
            else DevicePackInstallState(str(existing["state"]))
        )
        assert_valid_pack_transition(current_state, target_state)
        if existing is None:
            conn.execute(
                "INSERT INTO device_pack_versions"
                " (pack_id, version, state, merkle_root, installed_bytes,"
                " failure_reason, updated_at_epoch_s)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    pack_id,
                    version,
                    target_state.value,
                    merkle_root,
                    installed_bytes,
                    failure_reason,
                    now_ts,
                ),
            )
        else:
            conn.execute(
                "UPDATE device_pack_versions SET state = ?, merkle_root = ?,"
                " installed_bytes = ?, failure_reason = ?, updated_at_epoch_s = ?"
                " WHERE pack_id = ? AND version = ?",
                (
                    target_state.value,
                    merkle_root,
                    installed_bytes,
                    failure_reason,
                    now_ts,
                    pack_id,
                    version,
                ),
            )
        return target_state

    def download_pack_chunked(
        self,
        pack_id: str,
        *,
        bundle_override: SignedAppearancePackBundle | None = None,
        chunk_size_bytes: int = 512,
        interrupt_after_chunks: int | None = None,
    ) -> DownloadProgressReport:
        """Plan, pre-flight quota check, and stream pack chunks via HTTP 206 Range."""
        if isinstance(chunk_size_bytes, bool) or chunk_size_bytes <= 0:
            raise DeviceInstallerError("chunk_size_bytes must be a positive int")
        if interrupt_after_chunks is not None and (
            isinstance(interrupt_after_chunks, bool) or interrupt_after_chunks < 0
        ):
            raise DeviceInstallerError("interrupt_after_chunks must be >= 0")

        bundle = bundle_override if bundle_override is not None else self._catalog.get_pack(pack_id)
        existing_rec = self.get_pack_version_record(bundle.pack_id, bundle.version)
        if existing_rec is None or existing_rec.state in (
            DevicePackInstallState.NOT_INSTALLED,
            DevicePackInstallState.FAILED,
            DevicePackInstallState.CORRUPT,
            DevicePackInstallState.UPDATE_AVAILABLE,
        ):
            used_now = self.used_opfs_bytes()
            non_cas_bytes = sum(
                asset.size_bytes
                for asset in bundle.assets
                if not (self._cas_dir / asset.content_hash).is_file()
            )
            net_required_bytes = non_cas_bytes + self._safety_margin_bytes
            with self._immediate_tx() as conn:
                self._transition_pack_version_tx(
                    conn,
                    pack_id=bundle.pack_id,
                    version=bundle.version,
                    merkle_root=bundle.merkle_root,
                    target_state=DevicePackInstallState.PLANNED,
                    installed_bytes=0,
                )
                if used_now + net_required_bytes > self._quota_limit_bytes:
                    self._transition_pack_version_tx(
                        conn,
                        pack_id=bundle.pack_id,
                        version=bundle.version,
                        merkle_root=bundle.merkle_root,
                        target_state=DevicePackInstallState.FAILED,
                        installed_bytes=0,
                        failure_reason="INSUFFICIENT_DEVICE_STORAGE_QUOTA",
                    )
                    raise DeviceQuotaExceededError("INSUFFICIENT_DEVICE_STORAGE_QUOTA")
                self._transition_pack_version_tx(
                    conn,
                    pack_id=bundle.pack_id,
                    version=bundle.version,
                    merkle_root=bundle.merkle_root,
                    target_state=DevicePackInstallState.DOWNLOADING,
                    installed_bytes=0,
                )
                for asset in bundle.assets:
                    cas_path = self._cas_dir / asset.content_hash
                    init_offset = asset.size_bytes if cas_path.is_file() else 0
                    conn.execute(
                        "INSERT INTO device_asset_progress"
                        " (pack_id, version, asset_id, content_hash,"
                        " total_bytes, downloaded_offset)"
                        " VALUES (?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT(pack_id, version, asset_id) DO UPDATE SET"
                        " downloaded_offset = excluded.downloaded_offset",
                        (
                            bundle.pack_id,
                            bundle.version,
                            asset.asset_id,
                            asset.content_hash,
                            asset.size_bytes,
                            init_offset,
                        ),
                    )
        elif existing_rec.state is not DevicePackInstallState.DOWNLOADING:
            raise InvalidPackStateTransitionError(
                f"Cannot download pack {bundle.pack_id}@{bundle.version} "
                f"in state {existing_rec.state.value}"
            )

        return self._execute_range_transfer(
            bundle=bundle,
            chunk_size_bytes=chunk_size_bytes,
            interrupt_after_chunks=interrupt_after_chunks,
        )

    def resume_download(
        self,
        pack_id: str,
        *,
        version: str | None = None,
        bundle_override: SignedAppearancePackBundle | None = None,
        chunk_size_bytes: int = 512,
        interrupt_after_chunks: int | None = None,
    ) -> DownloadProgressReport:
        """Resume an interrupted DOWNLOADING pack from exact persisted byte offsets."""
        bundle = bundle_override if bundle_override is not None else self._catalog.get_pack(pack_id)
        target_ver = bundle.version if version is None else version
        rec = self.get_pack_version_record(bundle.pack_id, target_ver)
        if rec is None or rec.state is not DevicePackInstallState.DOWNLOADING:
            raise InvalidPackStateTransitionError(
                f"Pack {bundle.pack_id}@{target_ver} is not in DOWNLOADING state"
            )
        return self._execute_range_transfer(
            bundle=bundle,
            chunk_size_bytes=chunk_size_bytes,
            interrupt_after_chunks=interrupt_after_chunks,
        )

    def _execute_range_transfer(
        self,
        *,
        bundle: SignedAppearancePackBundle,
        chunk_size_bytes: int,
        interrupt_after_chunks: int | None,
    ) -> DownloadProgressReport:
        range_headers: list[str] = []
        chunks_fetched = 0
        bytes_fetched = 0
        interrupted = False

        for asset in bundle.assets:
            cas_path = self._cas_dir / asset.content_hash
            if cas_path.is_file():
                continue
            with self._lock:
                row = self._conn.execute(
                    "SELECT downloaded_offset FROM device_asset_progress"
                    " WHERE pack_id = ? AND version = ? AND asset_id = ?",
                    (bundle.pack_id, bundle.version, asset.asset_id),
                ).fetchone()
            offset = 0 if row is None else int(row["downloaded_offset"])
            part_path = self.part_file_path(bundle.pack_id, bundle.version, asset.asset_id)

            while offset < asset.size_bytes:
                if interrupt_after_chunks is not None and chunks_fetched >= interrupt_after_chunks:
                    interrupted = True
                    break
                end_byte = min(offset + chunk_size_bytes - 1, asset.size_bytes - 1)
                header = f"bytes={offset}-{end_byte}"
                range_headers.append(header)
                chunk = self._streamer.stream_range(bundle.pack_id, asset.asset_id, header)
                if chunk.status_code != 206:
                    raise DeviceInstallerError(f"Expected HTTP 206, got {chunk.status_code}")
                if not hmac.compare_digest(
                    hashlib.sha256(chunk.payload).hexdigest(), chunk.slice_sha256
                ):
                    raise CorruptPackError("Slice SHA-256 mismatch during range transfer")

                _append_bytes_at_offset_nofollow(part_path, offset, chunk.payload)
                offset += len(chunk.payload)
                chunks_fetched += 1
                bytes_fetched += len(chunk.payload)

                with self._immediate_tx() as conn:
                    conn.execute(
                        "UPDATE device_asset_progress SET downloaded_offset = ?"
                        " WHERE pack_id = ? AND version = ? AND asset_id = ?",
                        (offset, bundle.pack_id, bundle.version, asset.asset_id),
                    )
                    self._transition_pack_version_tx(
                        conn,
                        pack_id=bundle.pack_id,
                        version=bundle.version,
                        merkle_root=bundle.merkle_root,
                        target_state=DevicePackInstallState.DOWNLOADING,
                        installed_bytes=offset,
                    )
            if interrupted:
                break

        with self._lock:
            sum_row = self._conn.execute(
                "SELECT COALESCE(SUM(downloaded_offset), 0) AS total_persisted"
                " FROM device_asset_progress WHERE pack_id = ? AND version = ?",
                (bundle.pack_id, bundle.version),
            ).fetchone()
        total_persisted = 0 if sum_row is None else int(sum_row["total_persisted"])

        if interrupted or total_persisted < bundle.total_bytes:
            return DownloadProgressReport(
                pack_id=bundle.pack_id,
                version=bundle.version,
                state=DevicePackInstallState.DOWNLOADING,
                chunks_fetched_this_call=chunks_fetched,
                bytes_fetched_this_call=bytes_fetched,
                total_persisted_bytes=total_persisted,
                total_pack_bytes=bundle.total_bytes,
                range_headers_requested=tuple(range_headers),
                interrupted=True,
            )

        final_rec = self.verify_and_activate_pack(bundle)
        return DownloadProgressReport(
            pack_id=bundle.pack_id,
            version=bundle.version,
            state=final_rec.state,
            chunks_fetched_this_call=chunks_fetched,
            bytes_fetched_this_call=bytes_fetched,
            total_persisted_bytes=total_persisted,
            total_pack_bytes=bundle.total_bytes,
            range_headers_requested=tuple(range_headers),
            interrupted=False,
        )

    def verify_and_activate_pack(
        self, bundle: SignedAppearancePackBundle
    ) -> DevicePackInstallRecord:
        """Transition DOWNLOADING -> VERIFYING -> INSTALLED -> ACTIVE or quarantine CORRUPT."""
        with self._immediate_tx() as conn:
            self._transition_pack_version_tx(
                conn,
                pack_id=bundle.pack_id,
                version=bundle.version,
                merkle_root=bundle.merkle_root,
                target_state=DevicePackInstallState.VERIFYING,
                installed_bytes=bundle.total_bytes,
            )

        try:
            bundle.verify_signatures(self._catalog.key_ring)
        except (CatalogSignatureError, Exception) as exc:
            self._mark_corrupt_and_quarantine(
                bundle=bundle, reason=f"MANIFEST_SIGNATURE_INVALID:{exc}", bad_asset_path=None
            )
            raise CorruptPackError(f"Pack signature verification failed: {exc}") from exc

        staged_blobs: list[tuple[str, str, bytes]] = []
        for asset in bundle.assets:
            cas_path = self._cas_dir / asset.content_hash
            part_path = self.part_file_path(bundle.pack_id, bundle.version, asset.asset_id)
            source_path = cas_path if cas_path.is_file() else part_path
            if not source_path.is_file():
                self._mark_corrupt_and_quarantine(
                    bundle=bundle,
                    reason=f"MISSING_PART_FILE:{asset.asset_id}",
                    bad_asset_path=None,
                )
                raise CorruptPackError(f"Missing assembled asset bytes for {asset.asset_id}")

            data = _read_bytes_nofollow(source_path)
            observed_sha = hashlib.sha256(data).hexdigest()
            proof = bundle.build_merkle_inclusion_proof(asset.asset_id)
            merkle_valid = verify_merkle_inclusion_proof(
                asset.asset_id, observed_sha, bundle.merkle_root, proof
            )
            if (
                len(data) != asset.size_bytes
                or not hmac.compare_digest(observed_sha, asset.content_hash)
                or not merkle_valid
            ):
                self._mark_corrupt_and_quarantine(
                    bundle=bundle,
                    reason=f"ASSET_HASH_OR_MERKLE_CORRUPT:{asset.asset_id}",
                    bad_asset_path=part_path if part_path.exists() else None,
                )
                raise CorruptPackError(
                    f"Asset {asset.asset_id} failed SHA-256 or RFC 6962 Merkle verification"
                )
            staged_blobs.append((asset.asset_id, asset.content_hash, data))

        # Write verified CAS blobs & clean up .part files before atomic SQLite swap
        for asset_id, content_hash, data in staged_blobs:
            cas_target = self._cas_dir / content_hash
            if not cas_target.is_file():
                tmp_stage = self._staging_dir / f"{content_hash}.{uuid.uuid4().hex}.tmp"
                _write_bytes_nofollow(tmp_stage, data)
                os.replace(tmp_stage, cas_target)
            part_path = self.part_file_path(bundle.pack_id, bundle.version, asset_id)
            if part_path.exists():
                part_path.unlink()

        now_ts = int(time.time())
        with self._immediate_tx() as conn:
            self._transition_pack_version_tx(
                conn,
                pack_id=bundle.pack_id,
                version=bundle.version,
                merkle_root=bundle.merkle_root,
                target_state=DevicePackInstallState.INSTALLED,
                installed_bytes=bundle.total_bytes,
                now_epoch_s=now_ts,
            )
            for asset in bundle.assets:
                conn.execute(
                    "INSERT OR REPLACE INTO device_cas_refs"
                    " (pack_id, version, asset_id, content_hash, size_bytes)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        bundle.pack_id,
                        bundle.version,
                        asset.asset_id,
                        asset.content_hash,
                        asset.size_bytes,
                    ),
                )

            prev_active = conn.execute(
                "SELECT active_version FROM device_active_packs WHERE pack_id = ?",
                (bundle.pack_id,),
            ).fetchone()
            if prev_active is not None and str(prev_active["active_version"]) != bundle.version:
                old_ver = str(prev_active["active_version"])
                old_row = conn.execute(
                    "SELECT merkle_root, installed_bytes FROM device_pack_versions"
                    " WHERE pack_id = ? AND version = ?",
                    (bundle.pack_id, old_ver),
                ).fetchone()
                if old_row is not None:
                    self._transition_pack_version_tx(
                        conn,
                        pack_id=bundle.pack_id,
                        version=old_ver,
                        merkle_root=str(old_row["merkle_root"]),
                        target_state=DevicePackInstallState.NOT_INSTALLED,
                        installed_bytes=int(old_row["installed_bytes"]),
                        failure_reason=f"SUPERSEDED_BY_{bundle.version}",
                        now_epoch_s=now_ts,
                    )

            self._transition_pack_version_tx(
                conn,
                pack_id=bundle.pack_id,
                version=bundle.version,
                merkle_root=bundle.merkle_root,
                target_state=DevicePackInstallState.ACTIVE,
                installed_bytes=bundle.total_bytes,
                now_epoch_s=now_ts,
            )
            conn.execute(
                "INSERT INTO device_active_packs (pack_id, active_version, activated_at_epoch_s)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT(pack_id) DO UPDATE SET"
                " active_version = excluded.active_version,"
                " activated_at_epoch_s = excluded.activated_at_epoch_s",
                (bundle.pack_id, bundle.version, now_ts),
            )

        pointer_payload = json.dumps(
            {
                "pack_id": bundle.pack_id,
                "active_version": bundle.version,
                "merkle_root": bundle.merkle_root,
                "activated_at_epoch_s": now_ts,
            },
            sort_keys=True,
        ).encode("utf-8")
        _write_bytes_nofollow(self._active_dir / f"{bundle.pack_id}.json", pointer_payload)

        rec = self.get_pack_version_record(bundle.pack_id, bundle.version)
        assert rec is not None
        return rec

    def _mark_corrupt_and_quarantine(
        self,
        *,
        bundle: SignedAppearancePackBundle,
        reason: str,
        bad_asset_path: Path | None,
    ) -> None:
        if bad_asset_path is not None and bad_asset_path.exists():
            q_target = self._quarantine_dir / f"{bad_asset_path.name}.corrupt"
            shutil.move(str(bad_asset_path), str(q_target))
        with self._immediate_tx() as conn:
            self._transition_pack_version_tx(
                conn,
                pack_id=bundle.pack_id,
                version=bundle.version,
                merkle_root=bundle.merkle_root,
                target_state=DevicePackInstallState.CORRUPT,
                installed_bytes=0,
                failure_reason=reason,
            )

    def acquire_render_lease(
        self,
        pack_id: str,
        version: str,
        lease_owner: str,
        ttl_seconds: int,
        *,
        now_epoch_s: int | None = None,
    ) -> DeviceRenderLease:
        """Pin an ACTIVE pack version during an in-flight AI render."""
        if not isinstance(lease_owner, str) or not lease_owner.strip():
            raise DeviceInstallerError("lease_owner must be a non-empty string")
        if isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
            raise DeviceInstallerError("ttl_seconds must be a positive int")
        rec = self.get_pack_version_record(pack_id, version)
        if rec is None or rec.state is not DevicePackInstallState.ACTIVE:
            raise DeviceInstallerError(
                f"Cannot acquire render lease on non-ACTIVE pack {pack_id}@{version}"
            )
        now_ts = int(time.time()) if now_epoch_s is None else now_epoch_s
        lease = DeviceRenderLease(
            lease_id=f"lease_{uuid.uuid4().hex}",
            pack_id=pack_id,
            version=version,
            lease_owner=lease_owner,
            acquired_at_epoch_s=now_ts,
            expires_at_epoch_s=now_ts + ttl_seconds,
        )
        with self._immediate_tx() as conn:
            conn.execute(
                "INSERT INTO device_render_leases"
                " (lease_id, pack_id, version, lease_owner,"
                " acquired_at_epoch_s, expires_at_epoch_s)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    lease.lease_id,
                    lease.pack_id,
                    lease.version,
                    lease.lease_owner,
                    lease.acquired_at_epoch_s,
                    lease.expires_at_epoch_s,
                ),
            )
        return lease

    def release_render_lease(self, lease_id: str) -> None:
        with self._immediate_tx() as conn:
            conn.execute("DELETE FROM device_render_leases WHERE lease_id = ?", (lease_id,))

    def has_active_lease(
        self, pack_id: str, version: str | None = None, *, now_epoch_s: int | None = None
    ) -> bool:
        self._ensure_open()
        now_ts = int(time.time()) if now_epoch_s is None else now_epoch_s
        with self._lock:
            if version is None:
                row = self._conn.execute(
                    "SELECT 1 FROM device_render_leases"
                    " WHERE pack_id = ? AND expires_at_epoch_s > ? LIMIT 1",
                    (pack_id, now_ts),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT 1 FROM device_render_leases"
                    " WHERE pack_id = ? AND version = ? AND expires_at_epoch_s > ? LIMIT 1",
                    (pack_id, version, now_ts),
                ).fetchone()
        return row is not None

    def uninstall_pack(
        self,
        pack_id: str,
        *,
        now_epoch_s: int | None = None,
        allow_core_uninstall: bool = False,
    ) -> None:
        if pack_id == CORE_MANDATORY_PACK_ID and not allow_core_uninstall:
            raise DeviceInstallerError("Cannot uninstall mandatory core appearance pack")
        now_ts = int(time.time()) if now_epoch_s is None else now_epoch_s
        if self.has_active_lease(pack_id, now_epoch_s=now_ts):
            raise ActiveRenderLeaseError(
                f"Cannot uninstall pack {pack_id!r}: pinned by an active render lease"
            )
        active_rec = self.get_active_pack_record(pack_id)
        if active_rec is None:
            return
        with self._immediate_tx() as conn:
            conn.execute("DELETE FROM device_active_packs WHERE pack_id = ?", (pack_id,))
            self._transition_pack_version_tx(
                conn,
                pack_id=pack_id,
                version=active_rec.version,
                merkle_root=active_rec.merkle_root,
                target_state=DevicePackInstallState.NOT_INSTALLED,
                installed_bytes=0,
                now_epoch_s=now_ts,
            )
        active_ptr = self._active_dir / f"{pack_id}.json"
        if active_ptr.exists():
            active_ptr.unlink()

    def garbage_collect_cas(self, *, now_epoch_s: int | None = None) -> GarbageCollectionReport:
        """Delete only unreferenced CAS blobs; preserve blobs pinned by packs or leases."""
        self._ensure_open()
        now_ts = int(time.time()) if now_epoch_s is None else now_epoch_s
        with self._lock:
            live_pack_rows = self._conn.execute(
                "SELECT r.content_hash FROM device_cas_refs r"
                " JOIN device_pack_versions v"
                "   ON r.pack_id = v.pack_id AND r.version = v.version"
                " WHERE v.state IN ('ACTIVE', 'INSTALLED')"
            ).fetchall()
            leased_rows = self._conn.execute(
                "SELECT r.content_hash FROM device_cas_refs r"
                " JOIN device_render_leases l"
                "   ON r.pack_id = l.pack_id AND r.version = l.version"
                " WHERE l.expires_at_epoch_s > ?",
                (now_ts,),
            ).fetchall()

        pinned_hashes = {str(r["content_hash"]) for r in live_pack_rows} | {
            str(r["content_hash"]) for r in leased_rows
        }
        reclaimed = 0
        deleted: list[str] = []
        retained: list[str] = []
        for blob in sorted(self._cas_dir.iterdir()):
            if not blob.is_file() or blob.is_symlink():
                continue
            chash = blob.name
            if chash in pinned_hashes:
                retained.append(chash)
            else:
                reclaimed += blob.stat().st_size
                blob.unlink()
                deleted.append(chash)
        return GarbageCollectionReport(
            reclaimed_bytes=reclaimed,
            deleted_hashes=tuple(deleted),
            retained_hashes=tuple(retained),
        )

    def read_verified_cas_blob(self, content_hash: str) -> bytes:
        cas_path = self._cas_dir / content_hash
        if not cas_path.is_file():
            raise CorruptPackError(f"CAS blob missing on device: {content_hash}")
        raw = _read_bytes_nofollow(cas_path)
        observed = hashlib.sha256(raw).hexdigest()
        if not hmac.compare_digest(observed, content_hash):
            raise CorruptPackError(f"CAS blob SHA-256 tampered on disk: {content_hash}")
        return raw


# --------------------------------------------------------------------------- #
# Static ES2022 Frontend PWA Client Contract Validator
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PwaClientJsValidationReport:
    valid: bool
    js_path: str
    byte_size: int
    sha256: str
    exported_symbols: tuple[str, ...]
    problems: tuple[str, ...]


def _check_balanced_js_delimiters(source: str) -> list[str]:
    """Lexer-aware delimiter check handling comments, strings, and template literals."""
    stack: list[str] = []
    matching = {")": "(", "}": "{", "]": "["}
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            end_comment = source.find("*/", i + 2)
            if end_comment == -1:
                return ["Unclosed block comment /* in JS module"]
            i = end_comment + 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if source[i] == "\\":
                    i += 2
                    continue
                if source[i] == quote:
                    i += 1
                    break
                i += 1
            else:
                return [f"Unclosed string literal ({quote}) in JS module"]
            continue
        if ch in "({[":
            stack.append(ch)
        elif ch in ")}]":
            if not stack or stack[-1] != matching[ch]:
                return [f"Mismatched closing delimiter {ch!r} at offset {i}"]
            stack.pop()
        i += 1
    if stack:
        return [f"Unclosed delimiter(s) remaining at EOF: {stack}"]
    return []


def validate_pwa_client_js_contract(
    js_path: Path | None = None,
) -> PwaClientJsValidationReport:
    """Verify the ES2022 PWA client exports, state machine tokens, OPFS & WebCrypto calls."""
    target = DEFAULT_PWA_CLIENT_JS_PATH if js_path is None else Path(js_path)
    if not target.is_file():
        return PwaClientJsValidationReport(
            valid=False,
            js_path=str(target),
            byte_size=0,
            sha256="",
            exported_symbols=(),
            problems=("JS module file does not exist",),
        )
    raw = target.read_bytes()
    source = raw.decode("utf-8")
    problems: list[str] = _check_balanced_js_delimiters(source)

    required_exports = (
        "PubgResourceGateController",
        "OpfsPackInstaller",
        "PrometheusPlaygroundClient",
    )
    found_exports: list[str] = []
    for sym in required_exports:
        if re.search(rf"\bexport\s+class\s+{sym}\b", source):
            found_exports.append(sym)
        else:
            problems.append(f"Missing required ES2022 class export: {sym}")

    for state in DevicePackInstallState:
        if f'"{state.value}"' not in source:
            problems.append(f"Missing state literal {state.value!r} in JS state machine")

    required_apis = (
        "navigator.storage.estimate",
        "navigator.storage.getDirectory",
        "crypto.subtle.digest",
        '"SHA-256"',
        "indexedDB",
        "Range",
        "/marketplace/catalog",
        "/marketplace/gate-status",
        "/playground/counterfactual-run",
    )
    for token in required_apis:
        if token not in source:
            problems.append(f"Missing required Web/API token {token!r}")

    for forbidden in ("innerHTML", "outerHTML", "eval(", "new Function"):
        if forbidden in source:
            problems.append(f"Forbidden unsafe DOM/eval sink {forbidden!r} in JS client")

    return PwaClientJsValidationReport(
        valid=len(problems) == 0,
        js_path=str(target),
        byte_size=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        exported_symbols=tuple(found_exports),
        problems=tuple(problems),
    )
