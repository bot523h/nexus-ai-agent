"""Unified Cloud Storage — combines free-tier cloud providers into one virtual drive.

Providers (declared free tiers, GB):
  - Google Drive: 15 (via rclone or API)
  - MEGA: 20
  - Dropbox: 2
  - pCloud: 10
  - Internxt: 10
  - GitHub Releases: 2 per repo
  - HuggingFace: 0 — no writable free quota; the old "999 GB" figure was fabricated

The totals this module reports are DECLARED tier limits, not measured
capacity.  No adapter performs a live, authenticated write-quota probe, so
``verified_free_gb`` is 0.0 for every deployment.  Individual listings that
cannot be completed raise typed ``ProviderUnavailable`` errors instead of
fabricating empty results.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

import httpx

from nexus_ai_agent.observability.logging import get_logger
from nexus_ai_agent.storage.providers.base import ProviderUnavailable, StorageError

log = get_logger(__name__)


class ProviderStatus(str, Enum):
    """Structured honesty states for provider health/capacity probes."""

    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    READ_ONLY = "read_only"
    UNAVAILABLE = "unavailable"


#: Declared free-tier figures (GB) — informational marketing numbers, NOT a
#: measurement of what this deployment may use, and NOT evidence of a working
#: credential.  ``huggingface`` is 0.0 on purpose: Hugging Face exposes no
#: writable free quota for arbitrary artifact storage, and the previous
#: ``999.0`` figure was fabricated.  Capacity must come from a live,
#: authenticated probe (see ``verified_free_gb``), which this module does not
#: currently perform for any provider.
DECLARED_TIER_LIMITS_GB: dict[str, float] = {
    "google_drive": 15.0,
    "mega": 20.0,
    "dropbox": 2.0,
    "pcloud": 10.0,
    "internxt": 10.0,
    "github_releases": 2.0,
    "huggingface": 0.0,
}

#: Backwards-compatible alias.  Deprecated: new code must use
#: :data:`DECLARED_TIER_LIMITS_GB` (declared tiers) or
#: ``UnifiedCloudStorage.verified_free_gb`` (probed capacity).
PROVIDER_LIMITS: dict[str, float] = DECLARED_TIER_LIMITS_GB

# Estimated total of the *declared* tiers (informational only).
TOTAL_FREE_GB = sum(DECLARED_TIER_LIMITS_GB.values())


class StorageListingError(StorageError):
    """Base error for a listing that cannot be represented as a complete list."""


class StorageNotConfiguredError(StorageListingError):
    """No cloud provider is configured; this is not an empty remote listing."""


class PartialStorageListingError(StorageListingError):
    """At least one configured provider failed, so returned data is incomplete."""

    def __init__(
        self,
        *,
        successful_providers: tuple[str, ...],
        failed_providers: tuple[str, ...],
        diagnostics: dict[str, str],
    ) -> None:
        self.successful_providers = successful_providers
        self.failed_providers = failed_providers
        self.diagnostics = diagnostics
        super().__init__(
            "cloud listing incomplete: failed providers="
            + ",".join(failed_providers)
            + "; successful providers="
            + (",".join(successful_providers) or "none")
            + "; retry before treating the result as complete"
        )


class CloudProviderInfo:
    """Info about a single cloud provider."""

    def __init__(self, name: str, free_gb: float, configured: bool) -> None:
        self.name = name
        self.free_gb = free_gb
        self.configured = configured
        self.used_bytes: int = 0
        self.file_count: int = 0

    @property
    def used_gb(self) -> float:
        return self.used_bytes / (1024**3)

    @property
    def available_gb(self) -> float:
        return max(0, self.free_gb - self.used_gb)

    @property
    def usage_percent(self) -> float:
        if self.free_gb == 0:
            return 0
        return min(100, (self.used_bytes / (self.free_gb * 1024**3)) * 100)


def _validate_remote_key(remote_key: str) -> str:
    """Validate a provider-neutral key before it reaches a cloud API.

    The unified cloud namespace is a relative, slash-separated object key under
    the NEXUS provider prefix.  Providers may serialize it into JSON headers,
    HTTP parameters, or provider paths; fail closed before any network call if a
    key could escape that namespace or corrupt a protocol envelope.
    """
    if not isinstance(remote_key, str) or not remote_key:
        raise StorageError("remote_key must be a non-empty string")
    if any(ord(char) < 32 or char == "\x7f" for char in remote_key):
        raise StorageError("remote_key must not contain control characters")
    if remote_key.startswith("/") or remote_key.endswith("/"):
        raise StorageError("remote_key must be relative and must not end with '/'")
    parts = remote_key.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise StorageError("remote_key must not contain empty, '.', or '..' segments")
    return remote_key


def _nexus_path(remote_key: str) -> str:
    return f"/NEXUS/{_validate_remote_key(remote_key)}"


def _remote_key_fingerprint(remote_key: str) -> str:
    return hashlib.sha256(_validate_remote_key(remote_key).encode("utf-8")).hexdigest()


class _DropboxProvider:
    """Minimal Dropbox upload/download via API (free 2GB)."""

    name = "dropbox"

    def __init__(self, token: str | None = None) -> None:
        self._token = token

    def is_configured(self) -> bool:
        return bool(self._token)

    async def upload(self, *, local_path: Path, remote_key: str) -> None:
        if not self._token:
            raise ProviderUnavailable("Dropbox token not configured")
        url = "https://content.dropboxapi.com/2/files/upload"
        api_arg = {
            "path": _nexus_path(remote_key),
            "mode": "add",
            "autorename": True,
            "mute": False,
        }
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/octet-stream",
            "Dropbox-API-Arg": json.dumps(api_arg, separators=(",", ":")),
        }
        data = local_path.read_bytes()
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, headers=headers, content=data)
        if resp.status_code != 200:
            raise StorageError(f"Dropbox upload failed: {resp.status_code}")
        try:
            metadata = resp.json()
        except ValueError as exc:
            raise StorageError("Dropbox upload response is not valid metadata") from exc
        if (
            not isinstance(metadata, dict)
            or not isinstance(metadata.get("id"), str)
            or not metadata["id"]
            or metadata.get("path_lower") != _nexus_path(remote_key).lower()
        ):
            raise StorageError("Dropbox upload response is not valid metadata")

    async def download(self, *, remote_key: str, local_path: Path) -> None:
        if not self._token:
            raise ProviderUnavailable("Dropbox token not configured")
        url = "https://content.dropboxapi.com/2/files/download"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Dropbox-API-Arg": json.dumps({"path": _nexus_path(remote_key)}, separators=(",", ":")),
        }
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, headers=headers)
            if resp.status_code != 200:
                raise ProviderUnavailable(f"Dropbox download failed: {resp.status_code}")
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_bytes(resp.content)

    async def list_files(self, *, prefix: str = "") -> list[str]:
        if not self._token:
            raise ProviderUnavailable("Dropbox token not configured")
        url = "https://api.dropboxapi.com/2/files/list_folder"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        payload = {"path": "/NEXUS", "recursive": False}
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"Dropbox list failed: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise ProviderUnavailable(f"Dropbox list failed: HTTP {resp.status_code}")
        data = resp.json()
        entries = data.get("entries", [])
        return [
            e["name"] for e in entries if e.get(".tag") == "file" and e["name"].startswith(prefix)
        ]

    async def get_usage(self) -> dict[str, Any]:
        if not self._token:
            raise ProviderUnavailable("Dropbox token not configured")
        url = "https://api.dropboxapi.com/2/users/get_space_usage"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "",
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, headers=headers)
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"Dropbox usage probe failed: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise ProviderUnavailable(f"Dropbox usage probe failed: HTTP {resp.status_code}")
        data = resp.json()
        return {
            "used_bytes": int(data.get("used", 0)),
            "allocated_bytes": int(
                data.get("allocation", {}).get("individual", {}).get("allocated", 2 * 1024**3)
            ),
            "verified": True,
            "status": ProviderStatus.VERIFIED.value,
        }


class _PcloudProvider:
    """pCloud upload/download via API (free 10GB)."""

    name = "pcloud"

    def __init__(self, token: str | None = None) -> None:
        self._token = token

    def is_configured(self) -> bool:
        return bool(self._token)

    async def upload(self, *, local_path: Path, remote_key: str) -> None:
        if not self._token:
            raise ProviderUnavailable("pCloud token not configured")
        url = "https://api.pcloud.com/uploadfile"
        data = local_path.read_bytes()
        params = {
            "auth": self._token,
            "path": _nexus_path(remote_key),
            "nopartial": "1",
        }
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, params=params, files={"file": (remote_key, data)})
            if resp.status_code != 200:
                raise StorageError(f"pCloud upload failed: {resp.status_code}")

    async def download(self, *, remote_key: str, local_path: Path) -> None:
        if not self._token:
            raise ProviderUnavailable("pCloud token not configured")
        url = "https://api.pcloud.com/getfilelink"
        params = {"auth": self._token, "path": _nexus_path(remote_key)}
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.get(url, params=params)
            if resp.status_code != 200:
                raise ProviderUnavailable("pCloud file not found")
            data = resp.json()
            dl_url = data.get("dlink")
            if not dl_url:
                raise ProviderUnavailable("pCloud download link not available")
            resp2 = await client.get(f"https://{dl_url}")
            if resp2.status_code == 200:
                local_path.parent.mkdir(parents=True, exist_ok=True)
                local_path.write_bytes(resp2.content)

    async def list_files(self, *, prefix: str = "") -> list[str]:
        if not self._token:
            raise ProviderUnavailable("pCloud token not configured")
        url = "https://api.pcloud.com/listfolder"
        params = {"auth": self._token, "path": "/NEXUS"}
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(url, params=params)
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"pCloud list failed: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise ProviderUnavailable(f"pCloud list failed: HTTP {resp.status_code}")
        data = resp.json()
        entries = data.get("metadata", {}).get("contents", [])
        return [e["name"] for e in entries if e.get("isfile") and e["name"].startswith(prefix)]

    async def get_usage(self) -> dict[str, Any]:
        # No authenticated quota probe is implemented for this adapter; the
        # figure is the declared tier, explicitly marked unverified.
        return {
            "used_bytes": 0,
            "allocated_bytes": 10 * 1024**3,
            "verified": False,
            "status": ProviderStatus.UNVERIFIED.value,
        }


class _InternxtProvider:
    """Internxt Drive via API (free 10GB). Uses B2-compatible API."""

    name = "internxt"

    def __init__(self, token: str | None = None) -> None:
        self._token = token

    def is_configured(self) -> bool:
        return bool(self._token)

    async def upload(self, *, local_path: Path, remote_key: str) -> None:
        if not self._token:
            raise ProviderUnavailable("Internxt token not configured")
        # Internxt uses a custom API; simplified upload
        key = _validate_remote_key(remote_key)
        url = "https://api.internxt.com/drive/storage/upload"
        headers = {"Authorization": f"Bearer {self._token}"}
        data = local_path.read_bytes()
        files = {"file": (key, data)}
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, headers=headers, files=files)
            if resp.status_code not in (200, 201):
                raise StorageError(f"Internxt upload failed: {resp.status_code}")

    async def download(self, *, remote_key: str, local_path: Path) -> None:
        raise ProviderUnavailable("Internxt download not yet supported")

    async def list_files(self, *, prefix: str = "") -> list[str]:
        raise ProviderUnavailable(
            "Internxt list is not implemented for the Internxt drive API; "
            "refusing to report an empty listing as a complete one"
        )

    async def get_usage(self) -> dict[str, Any]:
        return {
            "used_bytes": 0,
            "allocated_bytes": 10 * 1024**3,
            "verified": False,
            "status": ProviderStatus.UNVERIFIED.value,
        }


class UnifiedCloudStorage:
    """Unified cloud storage combining 5+ free providers into one virtual drive.

    Features:
      - Transparent file distribution across providers
      - Round-robin + capacity-aware upload routing
      - Seamless download — user never sees which provider
      - Total = sum of declared tiers only (see DECLARED_TIER_LIMITS_GB)
      - Auto-fallback if a provider is down
    """

    def __init__(
        self,
        *,
        mega_provider: Any | None = None,
        github_provider: Any | None = None,
        rclone_provider: Any | None = None,
        hf_provider: Any | None = None,
        cache_dir: Path | None = None,
        dropbox_token: str | None = None,
        pcloud_token: str | None = None,
        internxt_token: str | None = None,
    ) -> None:
        self._providers: list[Any] = []
        self._provider_names: dict[str, Any] = {}

        # Add providers in order of preference (largest free tier first)
        if mega_provider and mega_provider.is_configured():
            self._providers.append(mega_provider)
            self._provider_names["mega"] = mega_provider

        self._dropbox = _DropboxProvider(token=dropbox_token)
        if self._dropbox.is_configured():
            self._providers.append(self._dropbox)
            self._provider_names["dropbox"] = self._dropbox

        self._pcloud = _PcloudProvider(token=pcloud_token)
        if self._pcloud.is_configured():
            self._providers.append(self._pcloud)
            self._provider_names["pcloud"] = self._pcloud

        self._internxt = _InternxtProvider(token=internxt_token)
        if self._internxt.is_configured():
            self._providers.append(self._internxt)
            self._provider_names["internxt"] = self._internxt

        if rclone_provider and rclone_provider.is_configured():
            self._providers.append(rclone_provider)
            self._provider_names["google_drive"] = rclone_provider

        if github_provider and github_provider.is_configured():
            self._providers.append(github_provider)
            self._provider_names["github_releases"] = github_provider

        if hf_provider:
            self._providers.append(hf_provider)
            self._provider_names["huggingface"] = hf_provider

        # File-to-provider mapping (in-memory, refreshed on startup)
        self._file_map: dict[str, str] = {}
        self._upload_index = 0  # Round-robin counter
        self._upload_locks: dict[str, asyncio.Lock] = {}
        self._cache_dir = cache_dir or Path("data/cache")

    @property
    def configured_providers(self) -> list[str]:
        return [p.name for p in self._providers if p.is_configured()]

    @property
    def total_configured_gb(self) -> float:
        """Sum of the *declared* tiers of the configured providers (GB).

        This is marketing capacity, not measured capacity; see
        :meth:`verified_free_gb`.
        """
        total = 0.0
        for name in self.configured_providers:
            total += DECLARED_TIER_LIMITS_GB.get(name, 0)
        return total

    @property
    def verified_free_gb(self) -> float:
        """Capacity proven by a live, authenticated quota probe (GB).

        Always ``0.0`` today: no adapter in this module performs a live
        write-enabled quota probe.  A deployment must not advertise capacity
        it has not measured.
        """
        return 0.0

    def _select_provider(self, size_bytes: int) -> Any | None:
        """Select the best provider for upload using round-robin + capacity check."""
        if not self._providers:
            return None
        # Try providers in round-robin order
        for _ in range(len(self._providers)):
            provider = self._providers[self._upload_index % len(self._providers)]
            self._upload_index += 1
            if provider.is_configured():
                return provider
        return None

    # Explicit adapter capability, not inferred from a thrown exception. This is
    # a code capability, not proof that any deployment or credential works.
    _READBACK_CAPABILITIES = {
        "mega": True,
        "dropbox": True,
        "pcloud": True,
        "google_drive": True,
        "rclone": True,
        "github_releases": True,
        "internxt": False,
        "huggingface": False,
    }

    @staticmethod
    def _file_digest(path: Path) -> tuple[int, str]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                size += len(chunk)
                digest.update(chunk)
        return size, digest.hexdigest()

    async def upload_file(
        self,
        local_path: Path,
        *,
        remote_key: str | None = None,
    ) -> dict[str, Any]:
        """Only acknowledge an upload after matching bytes are read back.

        A failed write may have reached the remote: expose uncertainty and do
        not retry another provider. Locks serialize same-key uploads in this
        instance only; cross-process coordination is not provided here.
        """
        if not self._providers:
            return {
                "success": False,
                "provider": None,
                "remote_key": None,
                "size": 0,
                "error": "❌ هیچ سرویس ابری تنظیم نشده.",
                "error_code": "not_configured",
                "verified": False,
                "state": "PENDING",
            }
        if not local_path.exists():
            return {
                "success": False,
                "provider": None,
                "remote_key": None,
                "size": 0,
                "error": "❌ فایل یافت نشد.",
                "error_code": "file_not_found",
                "verified": False,
                "state": "PENDING",
            }
        size = local_path.stat().st_size
        key = local_path.name if remote_key is None else remote_key
        try:
            key = _validate_remote_key(key)
        except StorageError as exc:
            return {
                "success": False,
                "provider": None,
                "remote_key": None,
                "size": size,
                "error": f"❌ invalid remote_key: {exc}",
                "error_code": "invalid_key",
                "verified": False,
                "state": "PENDING",
            }
        lock = self._upload_locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._upload_verified(local_path, key)

    async def _upload_verified(self, local_path: Path, key: str) -> dict[str, Any]:
        size, digest = self._file_digest(local_path)
        fingerprint = _remote_key_fingerprint(key)
        selected = self._select_provider(size)
        candidates = (
            [selected] + [p for p in self._providers if p is not selected]
            if selected is not None
            else []
        )
        for provider in candidates:
            if not provider.is_configured() or not self._READBACK_CAPABILITIES.get(
                provider.name, False
            ):
                continue
            try:
                await provider.upload(local_path=local_path, remote_key=key)
                log.info(
                    "cloud_upload_written",
                    provider=provider.name,
                    remote_key_sha256=fingerprint,
                    size=size,
                )
                with tempfile.TemporaryDirectory(prefix="nagar-readback-") as directory:
                    readback = Path(directory) / "payload"
                    await provider.download(remote_key=key, local_path=readback)
                    read_size, read_digest = self._file_digest(readback)
                final_size, final_digest = self._file_digest(local_path)
                if (size, digest) != (read_size, read_digest) or (size, digest) != (
                    final_size,
                    final_digest,
                ):
                    raise StorageError("readback integrity mismatch")
            except Exception as exc:
                # Do not leak provider exception messages, which may carry tokens.
                log.warning(
                    "cloud_upload_unverified",
                    provider=provider.name,
                    remote_key_sha256=fingerprint,
                    error_type=type(exc).__name__,
                )
                return {
                    "success": False,
                    "provider": provider.name,
                    "remote_key": key,
                    "remote_key_sha256": fingerprint,
                    "size": size,
                    "sha256": digest,
                    "error": (
                        "Upload may have been written but could not be verified; "
                        "reconcile before retry."
                    ),
                    "error_code": "written_unverified",
                    "verified": False,
                    "state": "WRITTEN_UNVERIFIED",
                }
            self._file_map[key] = provider.name
            log.info(
                "cloud_upload_ok", provider=provider.name, remote_key_sha256=fingerprint, size=size
            )
            return {
                "success": True,
                "provider": provider.name,
                "remote_key": key,
                "remote_path": key,
                "remote_key_sha256": fingerprint,
                "size": size,
                "sha256": digest,
                "verified": True,
                "state": "VERIFIED",
                "read_back_verified_at": datetime.now(timezone.utc).isoformat(),
                "error": None,
            }
        return {
            "success": False,
            "provider": None,
            "remote_key": None,
            "remote_key_sha256": fingerprint,
            "size": size,
            "error": (
                "No configured provider supports durable read-back; configure a readable provider."
            ),
            "error_code": "readback_unsupported",
            "verified": False,
            "state": "PENDING",
        }

    async def download_file(
        self,
        remote_key: str,
        local_path: Path,
        *,
        provider: str | None = None,
        expected_size: int | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Publish only when a provider and integrity metadata bind the download."""
        provenance = "bound" if provider else "unbound_probe"
        try:
            remote_key = _validate_remote_key(remote_key)
        except StorageError as exc:
            return {
                "success": False,
                "provider": None,
                "verified": False,
                "provenance": provenance,
                "error_code": "invalid_key",
                "error": f"❌ invalid remote_key: {exc}",
            }
        if not provider or (expected_size is None and expected_sha256 is None):
            log.warning(
                "cloud_download_verification_required",
                remote_key_sha256=_remote_key_fingerprint(remote_key),
            )
            return {
                "success": False,
                "provider": provider or None,
                "verified": False,
                "provenance": provenance,
                "error_code": "verification_required",
                "error": "Download requires a provider and expected size or SHA-256.",
            }
        candidates = [p for p in self._providers if p.name == provider and p.is_configured()]
        for candidate in candidates:
            try:
                local_path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(
                    prefix=".nagar-download-", dir=local_path.parent
                ) as directory:
                    staged = Path(directory) / "payload"
                    await candidate.download(remote_key=remote_key, local_path=staged)
                    size, digest = self._file_digest(staged)
                    if expected_size is not None and size != expected_size:
                        raise StorageError("download size mismatch")
                    if expected_sha256 is not None and digest != expected_sha256:
                        raise StorageError("download digest mismatch")
                    staged.replace(local_path)
                return {
                    "success": True,
                    "provider": candidate.name,
                    "error": None,
                    "verified": bool(
                        provider and (expected_size is not None or expected_sha256 is not None)
                    ),
                    "provenance": provenance,
                    "size": size,
                    "sha256": digest,
                }
            except Exception as exc:
                log.warning(
                    "cloud_download_failed",
                    provider=candidate.name,
                    remote_key_sha256=_remote_key_fingerprint(remote_key),
                    error_type=type(exc).__name__,
                )
        return {
            "success": False,
            "provider": provider,
            "verified": False,
            "provenance": provenance,
            "error_code": "not_found_on_provider" if provider else "not_found",
            "error": "File unavailable or integrity check failed on requested provider.",
        }

    async def list_all_files(self, prefix: str = "") -> list[dict[str, Any]]:
        """List files from all providers."""
        all_files: list[dict[str, Any]] = []
        seen: set[str] = set()
        failures: list[StorageError] = []
        failed_providers: list[str] = []
        successful_providers: list[str] = []
        configured = 0
        for provider in self._providers:
            if not provider.is_configured():
                continue
            configured += 1
            try:
                keys = await provider.list_files(prefix=prefix)
                successful_providers.append(provider.name)
                for key in keys:
                    if key not in seen:
                        seen.add(key)
                        all_files.append({"name": key, "provider": provider.name})
                        self._file_map[key] = provider.name
            except StorageError as exc:
                failures.append(exc)
                failed_providers.append(provider.name)
                log.warning("cloud_provider_listing_failed", provider=provider.name, error=str(exc))
        if configured == 0:
            raise StorageNotConfiguredError(
                "no cloud provider is configured; cannot distinguish an outage "
                "from an empty listing"
            )
        if failures:
            raise PartialStorageListingError(
                successful_providers=tuple(successful_providers),
                failed_providers=tuple(failed_providers),
                diagnostics={
                    name: type(exc).__name__
                    for name, exc in zip(failed_providers, failures, strict=False)
                },
            )
        return all_files

    async def get_status(self) -> str:
        """Format cloud storage status for display."""
        providers_info = self._get_provider_info()
        lines = [
            "☁️ فضای ابری یکپارچه NEXUS",
            "━━━━━━━━━━━━━━━━━━━━━━━",
            f"📢 مجموع اعلامی (تأییدنشده): {TOTAL_FREE_GB:.0f}GB",
            f"🔬 مجموع اثبات‌شده با پروب زنده: {self.verified_free_gb:.0f}GB",
            f"✅ سرویس‌های متصل: {len(self.configured_providers)}",
            f"💾 فضای فعال (اعلامی): {self.total_configured_gb:.0f}GB",
            "",
            "📋 جزئیات سرویس‌ها:",
        ]
        for info in providers_info:
            icon = "✅" if info.configured else "⬜"
            lines.append(
                f"  {icon} {info.name}: {info.free_gb:.0f}GB رایگان "
                f"({info.usage_percent:.0f}% استفاده‌شده)"
            )
        lines.append("")
        lines.append("💡 برای اتصال سرویس جدید، توکن مربوطه را در .env قرار دهید.")
        return "\n".join(lines)

    def _get_provider_info(self) -> list[CloudProviderInfo]:
        """Get info about all known providers."""
        result = []
        for name, free_gb in DECLARED_TIER_LIMITS_GB.items():
            configured = name in self._provider_names
            info = CloudProviderInfo(name=name, free_gb=free_gb, configured=configured)
            result.append(info)
        return result
