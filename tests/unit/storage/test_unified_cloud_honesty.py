from __future__ import annotations

import hashlib
import inspect
import secrets
from pathlib import Path
from typing import Any

import httpx
import pytest

from nexus_ai_agent.storage.providers.base import ProviderUnavailable
from nexus_ai_agent.storage.unified_cloud import UnifiedCloudStorage


class MemoryProvider:
    name = "mega"

    def __init__(self, *, corrupt: bool = False, unreadable: bool = False) -> None:
        self.objects: dict[str, bytes] = {}
        self.corrupt = corrupt
        self.unreadable = unreadable

    def is_configured(self) -> bool:
        return True

    async def upload(self, *, local_path: Path, remote_key: str) -> None:
        self.objects[remote_key] = local_path.read_bytes()

    async def download(self, *, remote_key: str, local_path: Path) -> None:
        if self.unreadable or remote_key not in self.objects:
            raise ProviderUnavailable("unavailable")
        local_path.write_bytes(b"bad" if self.corrupt else self.objects[remote_key])

    async def list_files(self, *, prefix: str = "") -> list[str]:
        return [key for key in self.objects if key.startswith(prefix)]


@pytest.fixture
def fake_http(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    requests: list[int] = []
    real_client = httpx.AsyncClient

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(1)
        return httpx.Response(201, json={"accepted": True})

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return requests


@pytest.mark.asyncio
async def test_internxt_acceptance_is_not_durable_success(
    tmp_path: Path, fake_http: list[int]
) -> None:
    source = tmp_path / "artifact"
    source.write_bytes(b"payload")
    storage = UnifiedCloudStorage(internxt_token=secrets.token_urlsafe())
    result = await storage.upload_file(source, remote_key="artifact")
    assert result["success"] is False
    assert not fake_http
    assert result.get("error_code") == "readback_unsupported"


@pytest.mark.asyncio
async def test_unreadable_first_provider_is_not_reported_as_verified(tmp_path: Path) -> None:
    source = tmp_path / "artifact"
    source.write_bytes(b"payload")
    storage = UnifiedCloudStorage(mega_provider=MemoryProvider(unreadable=True))
    result = await storage.upload_file(source, remote_key="artifact")
    assert result["success"] is False
    assert result.get("state") == "WRITTEN_UNVERIFIED"


@pytest.mark.asyncio
async def test_corrupted_readback_is_not_reported_as_success(tmp_path: Path) -> None:
    source = tmp_path / "artifact"
    source.write_bytes(b"payload")
    storage = UnifiedCloudStorage(mega_provider=MemoryProvider(corrupt=True))
    result = await storage.upload_file(source, remote_key="artifact")
    assert result["success"] is False
    assert result.get("state") == "WRITTEN_UNVERIFIED"


@pytest.mark.asyncio
async def test_bound_legacy_record_must_not_fallback_after_restart(tmp_path: Path) -> None:
    provider = MemoryProvider()
    provider.objects["artifact"] = b"other object"
    storage = UnifiedCloudStorage(mega_provider=provider, internxt_token=secrets.token_urlsafe())
    target = tmp_path / "download"
    # Exercise the actual legacy behavior on main until the scoped API exists.
    if "provider" in inspect.signature(storage.download_file).parameters:
        result = await storage.download_file(
            "artifact", target, provider="internxt", expected_size=7
        )
    else:
        result = await storage.download_file("artifact", target)
    assert result["success"] is False
    assert result.get("error_code") == "not_found_on_provider"
    assert not target.exists()


@pytest.mark.asyncio
async def test_unbound_probe_does_not_claim_verification(tmp_path: Path) -> None:
    provider = MemoryProvider()
    provider.objects["artifact"] = b"payload"
    storage = UnifiedCloudStorage(mega_provider=provider)
    result = await storage.download_file("artifact", tmp_path / "download")
    assert result["success"] is True
    assert result.get("verified") is False
    assert result.get("provenance") == "unbound_probe"


@pytest.mark.asyncio
async def test_failed_download_cannot_replace_existing_destination(tmp_path: Path) -> None:
    class BrokenProvider(MemoryProvider):
        async def download(self, *, remote_key: str, local_path: Path) -> None:
            local_path.write_bytes(b"partial")
            raise ProviderUnavailable("failed")

    target = tmp_path / "download"
    target.write_bytes(b"existing")
    storage = UnifiedCloudStorage(mega_provider=BrokenProvider())
    result = await storage.download_file("artifact", target)
    assert result["success"] is False
    assert target.read_bytes() == b"existing"


@pytest.mark.asyncio
async def test_verified_upload_reports_digest_and_state(tmp_path: Path) -> None:
    source = tmp_path / "artifact"
    source.write_bytes(b"payload")
    storage = UnifiedCloudStorage(mega_provider=MemoryProvider())
    result = await storage.upload_file(source, remote_key="artifact")
    assert result["success"] is True
    assert result.get("verified") is True
    assert result.get("state") == "VERIFIED"
    assert result.get("sha256") == hashlib.sha256(b"payload").hexdigest()
