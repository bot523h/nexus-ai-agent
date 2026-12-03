"""PWA offline + HTTP 206 range conformance emulator (Wave 7, item 5).

A deterministic emulator/verifier of the device-side resource-pack contract
shared by the ES2022 PWA client (``web/static/js/studio_resource_pack_pwa_client.js``),
the service-worker shell (``web/static/sw.js``), the SQLite-WAL/OPFS device
installer (:mod:`nexus_ai_agent.creative.playground_marketplace.device_pwa_installer`)
and the resumable range fetcher (:mod:`nexus_ai_agent.storage.resource_packs`).

Five scenarios, each measured on real bytes with real SHA-256 verification:

``FRESH_DEVICE_PUBG_GATE``
    a fresh device reports ``INSTALL_REQUIRED`` without writing a byte; after
    the mandatory core pack installs the gate reports ``READY``; the PWA client
    JS contract validates.
``MID_STREAM_CONNECTION_DROP_206_RESUME``
    the connection drops at 37 % and 81 % of the pack; every request is a
    ``Range: bytes=<offset>-`` answered with ``206`` whose ``Content-Range``
    starts at that offset, every slice passes its SHA-256, no byte is requested
    twice, and the pack activates.
``CORRUPT_CHUNK_QUARANTINE_AND_RETRY``
    a slice that is internally consistent but corrupts the blob is caught by the
    whole-blob hash: the part is quarantined, the pack is ``CORRUPT``, and a clean
    retry re-downloads and activates.
``OPFS_QUOTA_PRESSURE_PINNED_EVICTION``
    under quota pressure the least-recently-used *unpinned* blobs are evicted,
    revision-pinned blobs (``DurableRevisionPinningStore``) are never touched,
    and an impossible quota fails closed.
``OFFLINE_SERVICE_WORKER_STUDIO_BOOT``
    the ``sw.js`` shell precaches every studio asset the server actually
    serves, boots offline, falls back to the app shell for deep links and never
    serves or caches ``/api/``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, cast

from nexus_ai_agent.creative.playground_marketplace import appearance_catalog as ac
from nexus_ai_agent.creative.playground_marketplace import device_pwa_installer as dpi
from nexus_ai_agent.creative.studio.revision_pinning import DurableRevisionPinningStore
from nexus_ai_agent.storage.resource_packs.content_store import LocalContentStore
from nexus_ai_agent.storage.resource_packs.errors import RangeFetchInterrupted
from nexus_ai_agent.storage.resource_packs.pack_manifest import ResourceBlobEntry
from nexus_ai_agent.storage.resource_packs.resumable_range_fetcher import (
    LocalDirectoryPackSource,
    PackSource,
    RangeReply,
    ResumableRangeFetcher,
)

__all__ = [
    "PWA_SCENARIO_IDS",
    "DropInjectingRangeStreamer",
    "FaultInjectingRangeStreamer",
    "OfflineServiceWorkerEmulator",
    "PwaConformanceError",
    "PwaConformanceReport",
    "PwaConnectionDrop",
    "PwaQuotaExceededError",
    "PwaScenarioId",
    "PwaScenarioResult",
    "PwaShellFingerprint",
    "RangeRequestRecord",
    "ServiceWorkerShellContract",
    "ShellCacheEntry",
    "parse_service_worker_shell",
    "plan_pinned_lru_eviction",
    "run_pwa_conformance",
]

PwaScenarioId = Literal[
    "FRESH_DEVICE_PUBG_GATE",
    "MID_STREAM_CONNECTION_DROP_206_RESUME",
    "CORRUPT_CHUNK_QUARANTINE_AND_RETRY",
    "OPFS_QUOTA_PRESSURE_PINNED_EVICTION",
    "OFFLINE_SERVICE_WORKER_STUDIO_BOOT",
]

PWA_SCENARIO_IDS: Final[tuple[PwaScenarioId, ...]] = (
    "FRESH_DEVICE_PUBG_GATE",
    "MID_STREAM_CONNECTION_DROP_206_RESUME",
    "CORRUPT_CHUNK_QUARANTINE_AND_RETRY",
    "OPFS_QUOTA_PRESSURE_PINNED_EVICTION",
    "OFFLINE_SERVICE_WORKER_STUDIO_BOOT",
)

_DROP_FRACTIONS: Final[tuple[float, float]] = (0.37, 0.81)
_CHUNK_BYTES: Final[int] = 256
_QUOTA_BYTES: Final[int] = 64 * 1024 * 1024
_RANGE_HEADER_RE: Final[re.Pattern[str]] = re.compile(r"^bytes=(\d+)-(\d+)$")
_CONTENT_RANGE_RE: Final[re.Pattern[str]] = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")
_SHELL_ARRAY_RE: Final[re.Pattern[str]] = re.compile(r"const SHELL = \[(.*?)\];", re.DOTALL)
_SHELL_URL_RE: Final[re.Pattern[str]] = re.compile(r'"(/studio/[^"]*)"')
_STATIC_ROOT: Final[Path] = Path(dpi.DEFAULT_PWA_CLIENT_JS_PATH).parents[1]
_SW_PATH: Final[Path] = _STATIC_ROOT / "sw.js"
_MANIFEST_PATH: Final[Path] = _STATIC_ROOT / "manifest.webmanifest"
_APP_JS_PATH: Final[Path] = _STATIC_ROOT / "app.js"
_STUDIO_PREFIX: Final[str] = "/studio/"
#: ``api/studio_web.py`` serves exactly this URL -> file mapping under ``/studio/``;
#: it is reproduced here (not imported) so the emulator stays import-light.
_SERVED_ASSETS: Final[dict[str, Path]] = {
    "index.html": _STATIC_ROOT / "index.html",
    "app.js": _STATIC_ROOT / "app.js",
    "api.js": _STATIC_ROOT / "api.js",
    "dom.js": _STATIC_ROOT / "dom.js",
    "views.js": _STATIC_ROOT / "views.js",
    "i18n.js": _STATIC_ROOT / "i18n.js",
    "js/studio_resource_pack_pwa_client.js": dpi.DEFAULT_PWA_CLIENT_JS_PATH,
    "style.css": _STATIC_ROOT / "style.css",
    "sw.js": _SW_PATH,
    "manifest.webmanifest": _MANIFEST_PATH,
    "icon.svg": _STATIC_ROOT / "icon.svg",
    "icon-192.png": _STATIC_ROOT / "icon-192.png",
    "icon-512.png": _STATIC_ROOT / "icon-512.png",
    "fonts/vazirmatn.ttf": (
        _STATIC_ROOT.parents[1] / "creative" / "packs" / "caption" / "fonts" / "Vazirmatn.ttf"
    ),
}


class PwaConformanceError(RuntimeError):
    """Base class for conformance emulator refusals."""


class PwaConnectionDrop(ConnectionError):
    """Emulated mid-stream connection drop (the server never answers the range)."""


class PwaQuotaExceededError(PwaConformanceError):
    """The quota cannot be met without evicting revision-pinned bytes."""


# --------------------------------------------------------------------------- #
# Fault-injecting range streamer
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RangeRequestRecord:
    """One ``Range`` request as the device issued it and the server answered it."""

    asset_id: str
    range_header: str
    start_byte: int
    end_byte: int
    total_size: int
    status_code: int
    content_range: str
    slice_sha256: str
    slice_sha256_verified: bool
    payload_bytes: int
    corrupted: bool = False


class FaultInjectingRangeStreamer:
    """Wrap the catalog's :class:`HttpRangeSliceStreamer` with record + fault injection.

    * ``drop_after_bytes`` — cumulative byte thresholds at which the connection
      drops (``PwaConnectionDrop`` is raised *before* the slice is served).
    * ``corrupt`` — ``(asset_id, chunk_index)`` whose payload gets one flipped
      byte; the slice hash is recomputed so the slice is internally consistent
      (a corrupt origin, not a corrupt transport) and only the whole-blob hash
      can catch it.
    """

    def __init__(
        self,
        inner: ac.HttpRangeSliceStreamer,
        *,
        drop_after_bytes: Sequence[int] = (),
        corrupt: tuple[str, int] | None = None,
    ) -> None:
        self._inner = inner
        self._drop_thresholds = sorted(int(b) for b in drop_after_bytes)
        self._corrupt = corrupt
        self._per_asset_chunks: dict[str, int] = {}
        self.records: list[RangeRequestRecord] = []
        self.dropped_at_bytes: list[int] = []

    @property
    def bytes_served(self) -> int:
        return sum(r.payload_bytes for r in self.records)

    def stream_range(self, pack_id: str, asset_id: str, range_header: str) -> ac.RangeStreamChunk:
        served = self.bytes_served
        if self._drop_thresholds and served >= self._drop_thresholds[0]:
            self.dropped_at_bytes.append(self._drop_thresholds.pop(0))
            raise PwaConnectionDrop(f"connection dropped after {served} bytes")
        match = _RANGE_HEADER_RE.match(range_header)
        if match is None:
            raise PwaConformanceError(f"device issued a malformed range header {range_header!r}")
        chunk = self._inner.stream_range(pack_id, asset_id, range_header)
        index = self._per_asset_chunks.get(asset_id, 0)
        self._per_asset_chunks[asset_id] = index + 1
        payload = chunk.payload
        corrupted = False
        if self._corrupt is not None and self._corrupt == (asset_id, index) and payload:
            offset = len(payload) // 2
            payload = payload[:offset] + bytes([payload[offset] ^ 0x5A]) + payload[offset + 1 :]
            corrupted = True
            chunk = ac.RangeStreamChunk(
                status_code=chunk.status_code,
                pack_id=chunk.pack_id,
                asset_id=chunk.asset_id,
                start_byte=chunk.start_byte,
                end_byte=chunk.end_byte,
                total_size=chunk.total_size,
                content_range=chunk.content_range,
                payload=payload,
                slice_sha256=hashlib.sha256(payload).hexdigest(),
                total_sha256=chunk.total_sha256,
                merkle_root=chunk.merkle_root,
            )
        verified = hmac_compare_sha256(payload, chunk.slice_sha256)
        self.records.append(
            RangeRequestRecord(
                asset_id=asset_id,
                range_header=range_header,
                start_byte=int(match.group(1)),
                end_byte=int(match.group(2)),
                total_size=chunk.total_size,
                status_code=chunk.status_code,
                content_range=chunk.content_range,
                slice_sha256=chunk.slice_sha256,
                slice_sha256_verified=verified,
                payload_bytes=len(payload),
                corrupted=corrupted,
            )
        )
        return chunk


def hmac_compare_sha256(payload: bytes, digest_hex: str) -> bool:
    return hmac.compare_digest(hashlib.sha256(payload).hexdigest(), digest_hex)


DropInjectingRangeStreamer = FaultInjectingRangeStreamer


def _range_coverage_problems(records: Sequence[RangeRequestRecord]) -> tuple[str, ...]:
    """Contiguity/no-overlap audit of every range requested per asset."""
    problems: list[str] = []
    by_asset: dict[str, list[RangeRequestRecord]] = {}
    for record in records:
        by_asset.setdefault(record.asset_id, []).append(record)
    for asset_id, items in sorted(by_asset.items()):
        total = items[0].total_size
        cursor = 0
        for record in items:
            if record.start_byte != cursor:
                problems.append(
                    f"{asset_id}: range starts at {record.start_byte}, expected {cursor} "
                    "(re-download or gap)"
                )
            if record.status_code != 206:
                problems.append(f"{asset_id}: expected HTTP 206, got {record.status_code}")
            expected_content_range = f"bytes {record.start_byte}-{record.end_byte}/{total}"
            if record.content_range != expected_content_range:
                problems.append(
                    f"{asset_id}: Content-Range {record.content_range!r} != "
                    f"{expected_content_range!r}"
                )
            if not record.slice_sha256_verified:
                problems.append(f"{asset_id}: slice SHA-256 did not verify")
            if record.payload_bytes != record.end_byte - record.start_byte + 1:
                problems.append(f"{asset_id}: payload length disagrees with the range")
            cursor = record.end_byte + 1
        if cursor != total:
            problems.append(f"{asset_id}: ranges cover {cursor} of {total} bytes")
    return tuple(problems)


# --------------------------------------------------------------------------- #
# Pinned LRU eviction planner
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CasBlobUsage:
    """One blob in the simulated OPFS CAS with its recency."""

    content_hash: str
    size_bytes: int
    last_access_epoch_s: int


@dataclass(frozen=True)
class PinnedEvictionPlan:
    quota_limit_bytes: int
    used_bytes: int
    evicted: tuple[CasBlobUsage, ...]
    retained_pinned: tuple[CasBlobUsage, ...]
    retained_unpinned: tuple[CasBlobUsage, ...]
    reclaimed_bytes: int
    used_after_bytes: int

    def evicted_hashes(self) -> tuple[str, ...]:
        return tuple(blob.content_hash for blob in self.evicted)

    def to_dict(self) -> dict[str, Any]:
        return {
            "quota_limit_bytes": self.quota_limit_bytes,
            "used_bytes": self.used_bytes,
            "evicted": [b.content_hash for b in self.evicted],
            "retained_pinned": [b.content_hash for b in self.retained_pinned],
            "retained_unpinned": [b.content_hash for b in self.retained_unpinned],
            "reclaimed_bytes": self.reclaimed_bytes,
            "used_after_bytes": self.used_after_bytes,
        }


def plan_pinned_lru_eviction(
    blobs: Sequence[CasBlobUsage],
    *,
    quota_limit_bytes: int,
    pinned_hashes: frozenset[str] | set[str],
) -> PinnedEvictionPlan:
    """Evict least-recently-used *unpinned* blobs until usage fits the quota.

    Revision-pinned blobs are never evicted, even when they are the least
    recently used; if the pinned bytes alone exceed the quota the planner
    fails closed with :class:`PwaQuotaExceededError` rather than evicting them.
    """
    if quota_limit_bytes < 0:
        raise PwaConformanceError("quota_limit_bytes must be non-negative")
    unique = {blob.content_hash: blob for blob in blobs}
    if len(unique) != len(blobs):
        raise PwaConformanceError("duplicate content hash in CAS usage")
    pinned = frozenset(pinned_hashes)
    used = sum(blob.size_bytes for blob in unique.values())
    pinned_used = sum(blob.size_bytes for blob in unique.values() if blob.content_hash in pinned)
    if pinned_used > quota_limit_bytes:
        raise PwaQuotaExceededError(
            f"pinned bytes {pinned_used} exceed quota {quota_limit_bytes}; refusing to evict pins"
        )
    evicted: list[CasBlobUsage] = []
    candidates = sorted(
        (blob for blob in unique.values() if blob.content_hash not in pinned),
        key=lambda b: (b.last_access_epoch_s, b.content_hash),
    )
    current = used
    for blob in candidates:
        if current <= quota_limit_bytes:
            break
        evicted.append(blob)
        current -= blob.size_bytes
    evicted_set = {blob.content_hash for blob in evicted}
    return PinnedEvictionPlan(
        quota_limit_bytes=quota_limit_bytes,
        used_bytes=used,
        evicted=tuple(evicted),
        retained_pinned=tuple(
            b
            for b in sorted(unique.values(), key=lambda b: b.content_hash)
            if b.content_hash in pinned
        ),
        retained_unpinned=tuple(
            b
            for b in sorted(unique.values(), key=lambda b: b.content_hash)
            if b.content_hash not in pinned and b.content_hash not in evicted_set
        ),
        reclaimed_bytes=sum(blob.size_bytes for blob in evicted),
        used_after_bytes=current,
    )


def _write_blob(cas_dir: Path, payload: bytes) -> CasBlobUsage:
    cas_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(payload).hexdigest()
    target = cas_dir / digest
    target.write_bytes(payload)
    return CasBlobUsage(content_hash=digest, size_bytes=len(payload), last_access_epoch_s=0)


# --------------------------------------------------------------------------- #
# Service-worker shell contract + offline emulator
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ShellCacheEntry:
    url: str
    body: bytes
    content_type: str


@dataclass(frozen=True)
class ServiceWorkerShellContract:
    """Static facts parsed from ``sw.js`` (what the worker promises to do)."""

    shell_urls: tuple[str, ...]
    network_only_paths: tuple[str, ...]
    same_origin_only: bool
    get_only: bool
    studio_scope_only: bool
    falls_back_to_shell: bool
    deletes_stale_caches: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "shell_urls": list(self.shell_urls),
            "network_only_paths": list(self.network_only_paths),
            "same_origin_only": self.same_origin_only,
            "get_only": self.get_only,
            "studio_scope_only": self.studio_scope_only,
            "falls_back_to_shell": self.falls_back_to_shell,
            "deletes_stale_caches": self.deletes_stale_caches,
        }


def parse_service_worker_shell(source: str) -> ServiceWorkerShellContract:
    """Extract the shell list and the routing guards from the worker source."""
    match = _SHELL_ARRAY_RE.search(source)
    if match is None:
        raise PwaConformanceError("sw.js does not declare a SHELL array")
    shell_urls = tuple(_SHELL_URL_RE.findall(match.group(1)))
    network_only = tuple(sorted(set(re.findall(r'url\.pathname === "(/studio/[^"]+)"', source))))
    return ServiceWorkerShellContract(
        shell_urls=shell_urls,
        network_only_paths=network_only,
        same_origin_only="url.origin !== self.location.origin" in source,
        get_only='request.method !== "GET"' in source,
        studio_scope_only='url.pathname.startsWith("/studio/")' in source,
        falls_back_to_shell='caches.match("/studio/")' in source,
        deletes_stale_caches="caches.delete(key)" in source and "key !== CACHE" in source,
    )


def _served_asset(url: str) -> ShellCacheEntry | None:
    """Resolve a ``/studio/`` URL the way ``api/studio_web.py`` serves it."""
    if not url.startswith(_STUDIO_PREFIX):
        return None
    name = url[len(_STUDIO_PREFIX) :] or "index.html"
    if name.endswith("/"):
        name = name[:-1] or "index.html"
    path = _SERVED_ASSETS.get(name)
    if path is None or not path.is_file():
        return None
    return ShellCacheEntry(url=url, body=path.read_bytes(), content_type=name)


class OfflineServiceWorkerEmulator:
    """Deterministic model of the ``sw.js`` fetch/install/activate behaviour."""

    def __init__(self, contract: ServiceWorkerShellContract, *, build_id: str = "emulated") -> None:
        self.contract = contract
        self.cache_name = f"nagar-shell-{build_id}"
        self.cache: dict[str, ShellCacheEntry] = {}
        self.stale_caches_deleted: list[str] = []
        self.network_requests: list[str] = []

    def install(self) -> None:
        """``cache.addAll(SHELL)``: every URL must resolve or the install rejects."""
        entries = [_served_asset(url) for url in self.contract.shell_urls]
        missing = [
            url
            for url, entry in zip(self.contract.shell_urls, entries, strict=True)
            if entry is None
        ]
        if missing:
            raise PwaConformanceError(f"service worker install would reject: missing {missing}")
        self.cache = {entry.url: entry for entry in entries if entry is not None}

    def activate(self, stale: Sequence[str] = ()) -> None:
        for name in stale:
            if name.startswith("nagar-shell-") and name != self.cache_name:
                self.stale_caches_deleted.append(name)

    def handles(
        self, url: str, method: str = "GET", origin: str = "https://studio.invalid"
    ) -> bool:
        if not self.contract.get_only and method != "GET":
            return True
        if method != "GET":
            return False
        if not url.startswith("https://"):
            return False
        if url.split("/", 3)[2] != origin.split("//", 1)[1]:
            return not self.contract.same_origin_only
        path = "/" + url.split("/", 3)[3] if url.count("/") >= 3 else "/"
        if not path.startswith(_STUDIO_PREFIX):
            return not self.contract.studio_scope_only
        if path in self.contract.network_only_paths:
            return False
        return True

    def fetch(self, url: str, *, online: bool, method: str = "GET") -> ShellCacheEntry | None:
        """Network-first with the cached shell as the offline fallback (``None`` = passthrough)."""
        if not self.handles(url, method):
            self.network_requests.append(url)
            return None
        path = "/" + url.split("/", 3)[3]
        if online:
            self.network_requests.append(url)
            fresh = _served_asset(path)
            if fresh is not None and path in self.contract.shell_urls:
                self.cache[path] = fresh
            return fresh
        hit = self.cache.get(path)
        if hit is not None:
            return hit
        if self.contract.falls_back_to_shell:
            return self.cache.get("/studio/")
        return None


# --------------------------------------------------------------------------- #
# Results
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PwaScenarioResult:
    scenario_id: PwaScenarioId
    passed: bool
    checks: Mapping[str, float]
    violations: tuple[str, ...]
    detail: str
    digest_sha256: str
    elapsed_ns: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "passed": self.passed,
            "checks": dict(sorted(self.checks.items())),
            "violations": list(self.violations),
            "detail": self.detail,
            "digest_sha256": self.digest_sha256,
            "elapsed_ns": self.elapsed_ns,
        }


@dataclass(frozen=True)
class PwaShellFingerprint:
    """SHA-256 of the shipped client/worker/manifest bytes the scenarios ran against."""

    sw_sha256: str
    client_js_sha256: str
    manifest_sha256: str
    client_js_valid: bool
    shell_url_count: int


@dataclass(frozen=True)
class PwaConformanceReport:
    results: tuple[PwaScenarioResult, ...]
    shell: PwaShellFingerprint
    elapsed_ns: int = 0

    @property
    def all_passed(self) -> bool:
        return bool(self.results) and all(r.passed for r in self.results)

    @property
    def passed_count(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def total_count(self) -> int:
        return len(self.results)

    @property
    def composite_sha256(self) -> str:
        h = hashlib.sha256()
        h.update(self.shell.sw_sha256.encode())
        h.update(self.shell.client_js_sha256.encode())
        h.update(self.shell.manifest_sha256.encode())
        for r in self.results:
            body = r.digest_sha256.encode()
            h.update(len(body).to_bytes(8, "big"))
            h.update(body)
        return h.hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "creative.pwa-conformance/1",
            "all_passed": self.all_passed,
            "passed_count": self.passed_count,
            "total_count": self.total_count,
            "composite_sha256": self.composite_sha256,
            "shell": {
                "sw_sha256": self.shell.sw_sha256,
                "client_js_sha256": self.shell.client_js_sha256,
                "manifest_sha256": self.shell.manifest_sha256,
                "client_js_valid": self.shell.client_js_valid,
                "shell_url_count": self.shell.shell_url_count,
            },
            "scenarios": [r.to_dict() for r in self.results],
            "elapsed_ns": self.elapsed_ns,
        }


class _Checks:
    """Accumulates named boolean/float checks and the violations they imply."""

    def __init__(self) -> None:
        self.values: dict[str, float] = {}
        self.violations: list[str] = []

    def require(self, name: str, ok: bool, *, value: float | None = None, problem: str) -> None:
        self.values[name] = float(ok) if value is None else float(value)
        if not ok:
            self.violations.append(problem)

    def note(self, name: str, value: float) -> None:
        self.values[name] = float(value)

    def extend_problems(self, problems: Sequence[str]) -> None:
        self.violations.extend(problems)


def _result(
    scenario_id: PwaScenarioId,
    checks: _Checks,
    detail: str,
    elapsed_ns: int,
) -> PwaScenarioResult:
    canonical = json.dumps(
        {
            "scenario_id": scenario_id,
            "checks": {k: format(v, ".17g") for k, v in sorted(checks.values.items())},
            "violations": list(checks.violations),
            "detail": detail,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode()
    return PwaScenarioResult(
        scenario_id=scenario_id,
        passed=not checks.violations,
        checks=MappingProxyType(dict(checks.values)),
        violations=tuple(checks.violations),
        detail=detail,
        digest_sha256=hashlib.sha256(canonical).hexdigest(),
        elapsed_ns=elapsed_ns,
    )


def _streamer_arg(streamer: FaultInjectingRangeStreamer) -> ac.HttpRangeSliceStreamer:
    """The installer duck-types its streamer (``stream_range`` only); tell mypy."""
    return cast("ac.HttpRangeSliceStreamer", streamer)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _shell_fingerprint(contract: ServiceWorkerShellContract) -> PwaShellFingerprint:
    js = dpi.validate_pwa_client_js_contract(dpi.DEFAULT_PWA_CLIENT_JS_PATH)
    return PwaShellFingerprint(
        sw_sha256=_sha256_file(_SW_PATH),
        client_js_sha256=js.sha256,
        manifest_sha256=_sha256_file(_MANIFEST_PATH),
        client_js_valid=js.valid,
        shell_url_count=len(contract.shell_urls),
    )


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #


def _scenario_fresh_device_gate(workspace: Path, checks: _Checks) -> str:
    catalog = ac.build_default_marketplace_catalog()
    core = catalog.get_pack(dpi.CORE_MANDATORY_PACK_ID)
    fresh_root = workspace / "fresh-device"
    gate = dpi.PubgStyleDeviceResourceGate(
        device_root=fresh_root, catalog=catalog, quota_limit_bytes=_QUOTA_BYTES
    )
    before = gate.inspect_device_gate()
    checks.require(
        "gate_install_required",
        before.gate_status == "INSTALL_REQUIRED",
        problem=f"fresh device gate reported {before.gate_status!r}, expected INSTALL_REQUIRED",
    )
    checks.require(
        "gate_zero_write",
        not fresh_root.exists(),
        problem="the gate wrote to the device root before any install",
    )
    checks.note("network_download_bytes_before", float(before.network_download_bytes))
    checks.require(
        "network_download_equals_core_bytes",
        before.network_download_bytes == core.total_bytes,
        value=float(before.network_download_bytes),
        problem="gate download estimate does not equal the core pack size",
    )
    js = dpi.validate_pwa_client_js_contract(dpi.DEFAULT_PWA_CLIENT_JS_PATH)
    checks.require("client_js_contract_valid", js.valid, problem="PWA client JS contract invalid")
    checks.require(
        "client_js_contract_complete",
        len(js.exported_symbols) == 3 and not js.problems,
        value=float(len(js.exported_symbols)),
        problem=f"PWA client JS contract problems: {js.problems}",
    )
    with dpi.DevicePwaPackInstaller(
        device_root=workspace / "device", catalog=catalog, quota_limit_bytes=_QUOTA_BYTES
    ) as installer:
        progress = installer.download_pack_chunked(core.pack_id, chunk_size_bytes=_CHUNK_BYTES)
        active = installer.get_active_pack_record(core.pack_id)
        checks.require(
            "core_installed_active",
            progress.state is dpi.DevicePackInstallState.ACTIVE and active is not None,
            problem=f"core pack did not activate (state {progress.state.value})",
        )
        used = installer.used_opfs_bytes()
        checks.note("used_opfs_bytes", float(used))
        checks.require(
            "used_within_quota",
            used <= _QUOTA_BYTES,
            value=float(used),
            problem="install exceeded quota",
        )
        for asset in core.assets:
            blob = installer.read_verified_cas_blob(asset.content_hash)
            checks.require(
                f"cas_verified_{asset.asset_id}",
                len(blob) == asset.size_bytes,
                value=float(len(blob)),
                problem=f"CAS blob for {asset.asset_id} failed verification",
            )
    after = dpi.PubgStyleDeviceResourceGate(
        device_root=workspace / "device", catalog=catalog, quota_limit_bytes=_QUOTA_BYTES
    ).inspect_device_gate()
    checks.require(
        "gate_ready_after_install",
        after.gate_status == "READY",
        problem=f"gate reported {after.gate_status!r} after installing the core pack",
    )
    checks.require(
        "gate_storage_accounting_after_install",
        after.network_download_bytes == 0
        and after.used_storage_bytes >= core.total_bytes
        and after.available_quota_bytes == max(0, _QUOTA_BYTES - after.used_storage_bytes),
        value=float(after.used_storage_bytes),
        problem="gate storage accounting disagrees with the installed bytes",
    )
    return (
        f"fresh device {before.gate_status} -> {after.gate_status}; "
        f"{core.total_bytes} core bytes verified"
    )


def _scenario_connection_drop(workspace: Path, checks: _Checks) -> str:
    catalog = ac.build_default_marketplace_catalog()
    core = catalog.get_pack(dpi.CORE_MANDATORY_PACK_ID)
    thresholds = [int(fraction * core.total_bytes) for fraction in _DROP_FRACTIONS]
    streamer = FaultInjectingRangeStreamer(
        ac.HttpRangeSliceStreamer(catalog), drop_after_bytes=thresholds
    )
    with dpi.DevicePwaPackInstaller(
        device_root=workspace / "device",
        catalog=catalog,
        streamer=_streamer_arg(streamer),
        quota_limit_bytes=_QUOTA_BYTES,
    ) as installer:
        attempts = 0
        persisted_after_drop: list[int] = []
        report: dpi.DownloadProgressReport | None = None
        while attempts < 6:
            attempts += 1
            try:
                if attempts == 1:
                    report = installer.download_pack_chunked(
                        core.pack_id, chunk_size_bytes=_CHUNK_BYTES
                    )
                else:
                    report = installer.resume_download(core.pack_id, chunk_size_bytes=_CHUNK_BYTES)
            except PwaConnectionDrop:
                rec = installer.get_pack_version_record(core.pack_id, core.version)
                if rec is None or rec.state is not dpi.DevicePackInstallState.DOWNLOADING:
                    checks.violations.append("pack is not DOWNLOADING after a connection drop")
                    break
                persisted_after_drop.append(int(rec.installed_bytes))
                continue
            break
        if report is None:
            checks.violations.append("the download never completed after the drops")
            return "download did not complete"
        checks.note("attempts", float(attempts))
        checks.note("drops", float(len(streamer.dropped_at_bytes)))
        checks.require(
            "dropped_at_37_and_81_percent",
            len(streamer.dropped_at_bytes) == len(thresholds)
            and len(persisted_after_drop) == len(thresholds),
            value=float(len(streamer.dropped_at_bytes)),
            problem="the connection did not drop at both the 37% and 81% marks",
        )
        for served, (fraction, threshold) in zip(
            streamer.dropped_at_bytes, zip(_DROP_FRACTIONS, thresholds, strict=True), strict=False
        ):
            expected = fraction * core.total_bytes
            checks.require(
                f"drop_near_{int(fraction * 100)}pct",
                abs(served - expected) <= _CHUNK_BYTES and served == threshold,
                value=float(served),
                problem=f"drop at {served} bytes is not within one chunk of {expected:.0f}",
            )
        for persisted in persisted_after_drop:
            checks.require(
                f"offset_persisted_after_drop_{persisted}",
                0 < persisted < core.total_bytes,
                value=float(persisted),
                problem="no byte offset was persisted across the drop",
            )
        problems = _range_coverage_problems(streamer.records)
        checks.extend_problems(problems)
        checks.note("range_requests", float(len(streamer.records)))
        checks.require(
            "no_byte_requested_twice",
            sum(r.payload_bytes for r in streamer.records) == core.total_bytes,
            value=float(sum(r.payload_bytes for r in streamer.records)),
            problem="bytes served differ from the pack size (re-download or gap)",
        )
        checks.require(
            "every_slice_sha256_verified",
            all(r.slice_sha256_verified for r in streamer.records),
            problem="a 206 slice failed its SHA-256",
        )
        checks.require(
            "every_answer_was_206",
            all(r.status_code == 206 for r in streamer.records),
            problem="a range request was not answered with HTTP 206",
        )
        checks.require(
            "pack_activated",
            report.state is dpi.DevicePackInstallState.ACTIVE,
            problem=f"pack ended in state {report.state.value}",
        )
        for asset in core.assets:
            blob = installer.read_verified_cas_blob(asset.content_hash)
            checks.require(
                f"cas_blob_sha256_{asset.asset_id}",
                hashlib.sha256(blob).hexdigest() == asset.content_hash,
                problem=f"assembled blob for {asset.asset_id} does not hash to its content hash",
            )
    # The storage/resource_packs fetcher must show the same resume semantics on a
    # dropped transfer: it asks for exactly the persisted offset and never re-pulls.
    fetcher_root = workspace / "fetcher"
    origin = fetcher_root / "origin"
    origin.mkdir(parents=True, exist_ok=True)
    payload = bytes((i * 7 + 3) % 251 for i in range(5000))
    digest = hashlib.sha256(payload).hexdigest()
    blob_rel = f"blobs/{digest[:2]}/{digest}"
    (origin / blob_rel).parent.mkdir(parents=True, exist_ok=True)
    (origin / blob_rel).write_bytes(payload)
    entry = ResourceBlobEntry(
        relative_path="assets/probe.bin",
        sha256=digest,
        size_bytes=len(payload),
        acquisition_mode="remote_blob",
    )
    store = LocalContentStore(fetcher_root / "cas")
    source = _DroppingPackSource(LocalDirectoryPackSource(origin), drop_after=1850)
    interrupted = False
    try:
        ResumableRangeFetcher(source, store, chunk_size=512, max_attempts=1).fetch(entry)
    except RangeFetchInterrupted as exc:
        interrupted = True
        checks.require(
            "fetcher_part_kept_on_disk",
            store.part_path(digest).stat().st_size == exc.bytes_on_disk == 1850,
            value=float(exc.bytes_on_disk),
            problem="the interrupted .part does not hold exactly the received bytes",
        )
    checks.require(
        "fetcher_drop_surfaced", interrupted, problem="fetcher did not surface the emulated drop"
    )
    first_offsets = list(source.requested_offsets)
    outcome = ResumableRangeFetcher(source, store, chunk_size=512, max_attempts=3).fetch(entry)
    later_offsets = [off for _, off in source.requested_offsets[len(first_offsets) :]]
    checks.note("fetcher_resumed_from", float(outcome.resumed_from))
    checks.require(
        "fetcher_resumed_at_persisted_offset",
        outcome.resumed_from == 1850
        and first_offsets == [(blob_rel, 0)]
        and bool(later_offsets)
        and later_offsets[0] == 1850,
        value=float(outcome.resumed_from),
        problem=(
            "fetcher did not ask for Range: bytes=1850- after the drop "
            f"(offsets {source.requested_offsets})"
        ),
    )
    checks.require(
        "fetcher_no_redownload",
        outcome.sha256 == digest
        and outcome.bytes_transferred == len(payload) - 1850
        and store.verify_object(digest, len(payload)),
        value=float(outcome.bytes_transferred),
        problem="fetcher re-downloaded bytes it already had or stored a wrong blob",
    )
    return (
        f"{len(streamer.records)} range requests over {attempts} attempts, drops at "
        f"{streamer.dropped_at_bytes}, {core.total_bytes} bytes verified; fetcher resumed at "
        f"{outcome.resumed_from}"
    )


class _DroppingPackSource:
    """A ``PackSource`` whose first reply is cut after ``drop_after`` bytes."""

    def __init__(self, inner: PackSource, *, drop_after: int) -> None:
        self._inner = inner
        self._drop_after = drop_after
        self._dropped = False
        self.requested_offsets: list[tuple[str, int]] = []

    def open_range(self, key: str, offset: int) -> RangeReply:
        reply = self._inner.open_range(key, offset)
        self.requested_offsets.append((key, offset))
        if self._dropped:
            return reply
        self._dropped = True
        return RangeReply(
            reply.status, reply.start_offset, reply.total_size, _CutBody(reply, self._drop_after)
        )


class _CutBody:
    """A readable body that raises ``RangeFetchInterrupted`` after ``limit`` bytes."""

    def __init__(self, reply: RangeReply, limit: int) -> None:
        self._reply = reply
        self._remaining = limit
        self._limit = limit

    def read(self, size: int = -1, /) -> bytes:
        if self._remaining <= 0:
            raise RangeFetchInterrupted(
                f"connection dropped after {self._limit} bytes", bytes_on_disk=self._limit
            )
        wanted = self._remaining if size < 0 else min(size, self._remaining)
        chunk = self._reply.read(wanted)
        self._remaining -= len(chunk)
        return chunk

    def close(self) -> None:
        self._reply.body.close()


def _scenario_corrupt_chunk(workspace: Path, checks: _Checks) -> str:
    catalog = ac.build_default_marketplace_catalog()
    core = catalog.get_pack(dpi.CORE_MANDATORY_PACK_ID)
    victim = max(core.assets, key=lambda a: a.size_bytes)
    streamer = FaultInjectingRangeStreamer(
        ac.HttpRangeSliceStreamer(catalog), corrupt=(victim.asset_id, 2)
    )
    device_root = workspace / "device"
    with dpi.DevicePwaPackInstaller(
        device_root=device_root,
        catalog=catalog,
        streamer=_streamer_arg(streamer),
        quota_limit_bytes=_QUOTA_BYTES,
    ) as installer:
        caught = False
        try:
            installer.download_pack_chunked(core.pack_id, chunk_size_bytes=_CHUNK_BYTES)
        except dpi.CorruptPackError:
            caught = True
        checks.require(
            "corrupt_blob_refused",
            caught,
            problem="a corrupt blob was activated instead of refused",
        )
        rec = installer.get_pack_version_record(core.pack_id, core.version)
        corrupt_state = rec is not None and rec.state is dpi.DevicePackInstallState.CORRUPT
        checks.require("pack_marked_corrupt", corrupt_state, problem="pack not marked CORRUPT")
        reason = (rec.failure_reason if rec is not None else "") or ""
        checks.require(
            "failure_reason_names_asset",
            reason.startswith("ASSET_HASH_OR_MERKLE_CORRUPT:") and victim.asset_id in reason,
            problem=f"unexpected failure reason {reason!r}",
        )
        quarantined = (
            sorted(p.name for p in installer.quarantine_dir.iterdir())
            if installer.quarantine_dir.is_dir()
            else []
        )
        checks.require(
            "corrupt_part_quarantined",
            len(quarantined) == 1
            and quarantined[0].startswith(f"{core.pack_id}_{core.version}_{victim.asset_id}"),
            value=float(len(quarantined)),
            problem=f"quarantine holds {quarantined}, expected the victim part",
        )
        corrupted_records = [r for r in streamer.records if r.corrupted]
        checks.require(
            "corrupt_slice_was_internally_consistent",
            len(corrupted_records) == 1 and corrupted_records[0].slice_sha256_verified,
            problem="the corrupt slice did not pass its own slice hash (test setup invalid)",
        )
        checks.require(
            "no_cas_blob_for_victim",
            not (installer.cas_dir / victim.content_hash).is_file(),
            problem="the corrupt blob was promoted into the CAS",
        )
        # Retry with a clean origin: the quarantined part is not reused.
        clean = FaultInjectingRangeStreamer(ac.HttpRangeSliceStreamer(catalog))
        # Swap the fault source for the clean retry (the installer duck-types it).
        installer._streamer = _streamer_arg(clean)  # noqa: SLF001
        retry = installer.download_pack_chunked(core.pack_id, chunk_size_bytes=_CHUNK_BYTES)
        checks.require(
            "retry_activated",
            retry.state is dpi.DevicePackInstallState.ACTIVE,
            problem=f"retry ended in state {retry.state.value}",
        )
        victim_requests = [r for r in clean.records if r.asset_id == victim.asset_id]
        checks.require(
            "victim_restarted_from_zero",
            bool(victim_requests) and victim_requests[0].start_byte == 0,
            value=float(victim_requests[0].start_byte) if victim_requests else -1.0,
            problem="retry did not restart the corrupted asset from byte zero",
        )
        checks.require(
            "quarantine_evidence_retained",
            len(list(installer.quarantine_dir.iterdir())) == 1,
            problem="quarantine evidence was deleted by the retry",
        )
        blob = installer.read_verified_cas_blob(victim.content_hash)
        checks.require(
            "victim_blob_verified_after_retry",
            hashlib.sha256(blob).hexdigest() == victim.content_hash,
            problem="retried blob does not hash to its content hash",
        )
    return (
        f"corrupt slice in {victim.asset_id} caught by the whole-blob hash, part quarantined "
        f"({quarantined[0] if quarantined else 'none'}), clean retry activated"
    )


def _scenario_quota_pressure(workspace: Path, checks: _Checks) -> str:
    catalog = ac.build_default_marketplace_catalog()
    core = catalog.get_pack(dpi.CORE_MANDATORY_PACK_ID)
    device_root = workspace / "device"
    installer = dpi.DevicePwaPackInstaller(
        device_root=device_root, catalog=catalog, quota_limit_bytes=_QUOTA_BYTES
    )
    try:
        cas_dir = installer.cas_dir
        cas_dir.mkdir(parents=True, exist_ok=True)
        sizes = (1200, 800, 2000, 500, 1500, 300)
        epochs = (10, 20, 30, 40, 50, 60)
        blobs: list[CasBlobUsage] = []
        for index, (size, epoch) in enumerate(zip(sizes, epochs, strict=True)):
            payload = bytes((index * 31 + i) % 256 for i in range(size))
            digest = hashlib.sha256(payload).hexdigest()
            (cas_dir / digest).write_bytes(payload)
            blobs.append(CasBlobUsage(digest, size, epoch))
        total = sum(b.size_bytes for b in blobs)
        # The two least recently used blobs are revision-pinned from disk.
        pinned_store = DurableRevisionPinningStore(
            workspace / "pins.sqlite3", now=lambda: "2026-01-01T00:00:00+00:00"
        )
        try:
            pins = [
                pinned_store.pin_asset_from_disk(
                    asset_id=f"pack-asset-{i}",
                    file_path=cas_dir / blob.content_hash,
                    authorized_asset_root=cas_dir,
                )
                for i, blob in enumerate(blobs[:2])
            ]
            envelope = pinned_store.pin_revision(
                revision_id="rev-pwa-1",
                project_id="proj-pwa",
                tenant_id="tenant-pwa",
                session_id="session-pwa",
                turn_id="turn-1",
                revision_number=1,
                parent_revision_id=None,
                plan_id="plan-pwa",
                plan_jcs_sha256=hashlib.sha256(b"plan").hexdigest(),
                parameters_jcs_sha256=hashlib.sha256(b"params").hexdigest(),
                preview_digest=hashlib.sha256(b"preview").hexdigest(),
                input_asset_pins=pins,
            )
            pinned_hashes = frozenset(pin.content_sha256 for pin in envelope.input_asset_pins)
            stored = pinned_store.list_revisions("proj-pwa")
            checks.require(
                "pins_persisted",
                len(stored) == 1
                and frozenset(p.content_sha256 for p in stored[0].input_asset_pins)
                == pinned_hashes,
                value=float(len(pinned_hashes)),
                problem="revision pins were not persisted by DurableRevisionPinningStore",
            )
            for pin in envelope.input_asset_pins:
                checks.require(
                    f"pin_bytes_match_{pin.asset_id}",
                    hashlib.sha256((cas_dir / pin.content_sha256).read_bytes()).hexdigest()
                    == pin.content_sha256,
                    problem=f"pinned bytes for {pin.asset_id} do not match the pin digest",
                )
        finally:
            pinned_store.close()
        # Quota pressure: the core pack plus the installer's safety margin do not
        # fit next to the existing blobs unless 1500 bytes are evicted.
        quota = total + core.total_bytes + 4096 - 1500
        budget_for_existing = quota - core.total_bytes - 4096
        plan = plan_pinned_lru_eviction(
            blobs, quota_limit_bytes=budget_for_existing, pinned_hashes=pinned_hashes
        )
        checks.require(
            "eviction_needed",
            plan.used_bytes > budget_for_existing and bool(plan.evicted),
            value=float(plan.reclaimed_bytes),
            problem="no eviction was necessary for the pressure quota (test setup invalid)",
        )
        checks.require(
            "pinned_never_evicted",
            pinned_hashes.isdisjoint(plan.evicted_hashes())
            and {b.content_hash for b in plan.retained_pinned} == pinned_hashes,
            problem="an eviction candidate overlapped a revision-pinned blob",
        )
        evicted_order = [(b.last_access_epoch_s, b.content_hash) for b in plan.evicted]
        checks.require(
            "evicted_in_lru_order",
            evicted_order == sorted(evicted_order)
            and min(e for e, _ in evicted_order) > blobs[1].last_access_epoch_s,
            problem="eviction order is not least-recently-used first (after the pins)",
        )
        checks.require(
            "usage_within_quota_after_eviction",
            plan.used_after_bytes <= budget_for_existing
            and plan.reclaimed_bytes >= plan.used_bytes - budget_for_existing,
            value=float(plan.used_after_bytes),
            problem="eviction did not bring usage under the quota",
        )
        checks.require(
            "minimal_eviction",
            bool(plan.evicted)
            and plan.used_after_bytes + plan.evicted[-1].size_bytes > budget_for_existing,
            problem="eviction removed more blobs than the quota required",
        )
        impossible = False
        try:
            plan_pinned_lru_eviction(
                blobs,
                quota_limit_bytes=sum(b.size_bytes for b in blobs[:2]) - 1,
                pinned_hashes=pinned_hashes,
            )
        except PwaQuotaExceededError:
            impossible = True
        checks.require(
            "impossible_quota_fails_closed",
            impossible,
            problem="planner evicted pinned bytes to meet an impossible quota",
        )
        # Before the eviction the installer refuses the download under the same quota.
        refused = False
        try:
            with dpi.DevicePwaPackInstaller(
                device_root=device_root, catalog=catalog, quota_limit_bytes=quota
            ) as starving:
                starving.download_pack_chunked(core.pack_id, chunk_size_bytes=_CHUNK_BYTES)
        except dpi.DeviceQuotaExceededError:
            refused = True
        with dpi.DevicePwaPackInstaller(
            device_root=device_root, catalog=catalog, quota_limit_bytes=quota
        ) as inspector:
            starved_rec = inspector.get_pack_version_record(core.pack_id, core.version)
            starved_active = inspector.get_active_pack_record(core.pack_id)
            starved_cas = [
                asset.asset_id
                for asset in core.assets
                if (inspector.cas_dir / asset.content_hash).is_file()
            ]
        checks.require(
            "installer_refuses_over_quota",
            refused,
            problem="installer did not refuse a download that exceeds the quota",
        )
        # The refusal is atomic: no partial pack state, no CAS bytes, nothing active.
        checks.require(
            "over_quota_refusal_leaves_no_partial_state",
            starved_rec is None
            and starved_active is None
            and not starved_cas
            and dpi.PubgStyleDeviceResourceGate(
                device_root=device_root, catalog=catalog, quota_limit_bytes=quota
            )
            .inspect_device_gate()
            .gate_status
            == "INSTALL_REQUIRED",
            problem="the refused download left partial state on the device",
        )
        # Apply the plan, then prove the installer can install under that quota.
        for blob in plan.evicted:
            (cas_dir / blob.content_hash).unlink()
        with dpi.DevicePwaPackInstaller(
            device_root=device_root, catalog=catalog, quota_limit_bytes=quota
        ) as roomy:
            report = roomy.download_pack_chunked(core.pack_id, chunk_size_bytes=_CHUNK_BYTES)
        checks.require(
            "install_succeeds_after_eviction",
            report.state is dpi.DevicePackInstallState.ACTIVE,
            problem=f"install after eviction ended in state {report.state.value}",
        )
        for blob in plan.retained_pinned:
            checks.require(
                f"pinned_blob_intact_{blob.content_hash[:8]}",
                (cas_dir / blob.content_hash).is_file(),
                problem="a revision-pinned blob disappeared",
            )
        return (
            f"quota {quota} vs used {plan.used_bytes}: evicted {len(plan.evicted)} LRU blob(s) "
            f"({plan.reclaimed_bytes} bytes), {len(pinned_hashes)} pinned blob(s) retained, "
            "install ACTIVE"
        )
    finally:
        installer.close()


def _scenario_offline_boot(workspace: Path, checks: _Checks) -> str:
    sw_source = _SW_PATH.read_text(encoding="utf-8")
    contract = parse_service_worker_shell(sw_source)
    checks.note("shell_urls", float(len(contract.shell_urls)))
    required = {
        "/studio/",
        "/studio/app.js",
        "/studio/js/studio_resource_pack_pwa_client.js",
        "/studio/manifest.webmanifest",
    }
    checks.require(
        "shell_lists_studio_entrypoints",
        required <= set(contract.shell_urls),
        problem=f"sw.js SHELL misses {sorted(required - set(contract.shell_urls))}",
    )
    unserved = [url for url in contract.shell_urls if _served_asset(url) is None]
    checks.require(
        "shell_urls_all_served",
        not unserved,
        problem=f"SHELL URLs the server does not serve: {unserved}",
    )
    checks.require(
        "shell_excludes_api",
        not any("/api/" in url for url in contract.shell_urls),
        problem="SHELL caches an /api/ URL",
    )
    checks.require(
        "worker_guards_present",
        contract.get_only
        and contract.same_origin_only
        and contract.studio_scope_only
        and contract.falls_back_to_shell,
        problem="sw.js lacks one of the GET/same-origin//studio/-scope/shell-fallback guards",
    )
    checks.require(
        "worker_network_only_for_itself_and_session",
        {"/studio/sw.js", "/studio/session"} <= set(contract.network_only_paths),
        problem=(
            "sw.js must never cache itself or the credential exchange "
            f"(got {contract.network_only_paths})"
        ),
    )
    checks.require(
        "worker_deletes_stale_caches",
        contract.deletes_stale_caches,
        problem="sw.js activate does not delete stale caches",
    )
    app_js = _APP_JS_PATH.read_text(encoding="utf-8")
    checks.require(
        "app_registers_worker",
        bool(
            re.search(
                r'serviceWorker\.register\("/studio/sw\.js",\s*\{\s*scope:\s*"/studio/"\s*\}\)',
                app_js,
            )
        ),
        problem="app.js does not register /studio/sw.js with scope /studio/",
    )
    manifest = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
    checks.require(
        "manifest_standalone_studio",
        manifest.get("start_url") == "/studio/"
        and manifest.get("scope") == "/studio/"
        and manifest.get("display") == "standalone",
        problem="manifest.webmanifest is not a standalone /studio/ PWA",
    )
    icon_urls = [icon["src"] for icon in manifest.get("icons", [])]
    checks.require(
        "manifest_icons_served",
        bool(icon_urls) and all(_served_asset(u) is not None for u in icon_urls),
        problem=f"manifest icons not served: {icon_urls}",
    )
    emulator = OfflineServiceWorkerEmulator(contract)
    emulator.install()
    checks.require(
        "install_caches_every_shell_url",
        set(emulator.cache) == set(contract.shell_urls),
        problem="install did not cache every SHELL URL",
    )
    stale = ["nagar-shell-old", "unrelated-cache"]
    emulator.activate(stale)
    checks.require(
        "activate_deletes_only_stale_shell_caches",
        emulator.stale_caches_deleted == ["nagar-shell-old"],
        problem="activate deleted the wrong caches",
    )
    origin = "https://studio.invalid"
    mismatches = [
        url
        for url in contract.shell_urls
        if emulator.fetch(origin + url, online=False) != _served_asset(url)
    ]
    checks.require(
        "offline_shell_serves_exact_bytes",
        not mismatches,
        problem=f"offline shell responses differ from the served bytes: {mismatches}",
    )
    deep = emulator.fetch(origin + "/studio/jobs/does-not-exist", online=False)
    index = _served_asset("/studio/")
    checks.require(
        "offline_deep_link_falls_back_to_shell",
        deep is not None and index is not None and deep.body == index.body,
        problem="offline deep link did not fall back to the app shell",
    )
    api_calls = [
        emulator.fetch(origin + "/api/studio/v2/production-dr/status", online=False),
        emulator.fetch(origin + "/api/studio/v2/jobs", online=True),
    ]
    checks.require(
        "api_never_handled_by_worker",
        all(call is None for call in api_calls)
        and not any("/api/" in key for key in emulator.cache),
        problem="the worker handled or cached an /api/ request",
    )
    post = emulator.fetch(origin + "/studio/", online=False, method="POST")
    checks.require(
        "non_get_passthrough", post is None, problem="the worker answered a non-GET request"
    )
    cross = emulator.fetch("https://evil.invalid/studio/app.js", online=False)
    checks.require(
        "cross_origin_passthrough",
        cross is None,
        problem="the worker answered a cross-origin request",
    )
    fresh = emulator.fetch(origin + "/studio/app.js", online=True)
    checks.require(
        "online_network_first_refreshes_cache",
        fresh is not None and emulator.cache["/studio/app.js"].body == fresh.body,
        problem="online fetch did not refresh the cached shell asset",
    )
    return (
        f"{len(contract.shell_urls)} shell URLs cached, offline boot + deep-link fallback "
        "verified, /api/ untouched"
    )


_SCENARIO_RUNNERS: Final[dict[PwaScenarioId, Callable[[Path, _Checks], str]]] = {
    "FRESH_DEVICE_PUBG_GATE": _scenario_fresh_device_gate,
    "MID_STREAM_CONNECTION_DROP_206_RESUME": _scenario_connection_drop,
    "CORRUPT_CHUNK_QUARANTINE_AND_RETRY": _scenario_corrupt_chunk,
    "OPFS_QUOTA_PRESSURE_PINNED_EVICTION": _scenario_quota_pressure,
    "OFFLINE_SERVICE_WORKER_STUDIO_BOOT": _scenario_offline_boot,
}


def run_pwa_conformance(
    workspace: Path | None = None,
    *,
    scenarios: Sequence[PwaScenarioId] = PWA_SCENARIO_IDS,
    clock_ns: Callable[[], int] | None = None,
) -> PwaConformanceReport:
    """Run the requested scenarios under ``workspace`` (a temporary dir if omitted)."""
    clock = clock_ns or time.perf_counter_ns
    for scenario_id in scenarios:
        if scenario_id not in _SCENARIO_RUNNERS:
            raise PwaConformanceError(f"unknown PWA scenario {scenario_id!r}")
    contract = parse_service_worker_shell(_SW_PATH.read_text(encoding="utf-8"))
    shell = _shell_fingerprint(contract)
    started = clock()
    results: list[PwaScenarioResult] = []
    with tempfile.TemporaryDirectory(prefix="nexus-pwa-") as tmp:
        root = Path(workspace) if workspace is not None else Path(tmp)
        root.mkdir(parents=True, exist_ok=True)
        for index, scenario_id in enumerate(scenarios):
            scenario_root = root / f"{index:02d}-{scenario_id.lower()}"
            scenario_root.mkdir(parents=True, exist_ok=True)
            checks = _Checks()
            scenario_started = clock()
            try:
                detail = _SCENARIO_RUNNERS[scenario_id](scenario_root, checks)
            except Exception as exc:  # noqa: BLE001 - a crashing scenario is a failed scenario
                checks.violations.append(f"{type(exc).__name__}: {exc}")
                detail = "scenario raised"
            results.append(_result(scenario_id, checks, detail, max(0, clock() - scenario_started)))
    return PwaConformanceReport(
        results=tuple(results), shell=shell, elapsed_ns=max(0, clock() - started)
    )
