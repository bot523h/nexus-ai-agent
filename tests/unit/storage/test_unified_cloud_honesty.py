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
    provider.objects["artifact"] = b"other!!"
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
    assert result["success"] is False
    assert result.get("verified") is False
    assert result.get("provenance") == "unbound_probe"
    assert result.get("error_code") == "verification_required"
    assert not (tmp_path / "download").exists()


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


@pytest.mark.asyncio
async def test_http_200_empty_readback_is_not_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "artifact"
    source.write_bytes(b"payload")
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"")),
            **kwargs,
        )

    monkeypatch.setattr(httpx, "AsyncClient", client)
    result = await UnifiedCloudStorage(dropbox_token=secrets.token_urlsafe()).upload_file(source)
    assert result["success"] is False
    assert result.get("state") == "WRITTEN_UNVERIFIED"


@pytest.mark.asyncio
async def test_http_timeout_after_acceptance_is_observable_and_redacted(tmp_path: Path) -> None:
    secret = secrets.token_urlsafe()

    class TimeoutProvider(MemoryProvider):
        async def upload(self, *, local_path: Path, remote_key: str) -> None:
            await super().upload(local_path=local_path, remote_key=remote_key)
            raise httpx.ReadTimeout(secret)

    source = tmp_path / "artifact"
    source.write_bytes(b"payload")
    provider = TimeoutProvider()
    result = await UnifiedCloudStorage(mega_provider=provider).upload_file(source)
    assert result["success"] is False
    assert provider.objects["artifact"] == b"payload"
    assert result.get("state") == "WRITTEN_UNVERIFIED"
    assert secret not in repr(result)


@pytest.mark.asyncio
async def test_same_size_wrong_digest_is_not_accepted(tmp_path: Path) -> None:
    class WrongDigest(MemoryProvider):
        async def download(self, *, remote_key: str, local_path: Path) -> None:
            local_path.write_bytes(b"PAYLOAD")

    source = tmp_path / "artifact"
    source.write_bytes(b"payload")
    result = await UnifiedCloudStorage(mega_provider=WrongDigest()).upload_file(source)
    assert result["success"] is False
    assert result.get("state") == "WRITTEN_UNVERIFIED"


@pytest.mark.asyncio
async def test_bound_download_size_mismatch_preserves_destination(tmp_path: Path) -> None:
    provider = MemoryProvider()
    provider.objects["artifact"] = b"wrong length"
    target = tmp_path / "output"
    target.write_bytes(b"existing")
    storage = UnifiedCloudStorage(mega_provider=provider)
    if "provider" in inspect.signature(storage.download_file).parameters:
        result = await storage.download_file("artifact", target, provider="mega", expected_size=7)
    else:
        result = await storage.download_file("artifact", target)
    assert result["success"] is False
    assert target.read_bytes() == b"existing"


@pytest.mark.asyncio
async def test_same_key_uploads_are_serialized_within_instance(tmp_path: Path) -> None:
    import asyncio

    class YieldProvider(MemoryProvider):
        async def upload(self, *, local_path: Path, remote_key: str) -> None:
            await super().upload(local_path=local_path, remote_key=remote_key)
            await asyncio.sleep(0)

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    storage = UnifiedCloudStorage(mega_provider=YieldProvider())
    results = await asyncio.gather(
        storage.upload_file(first, remote_key="same"),
        storage.upload_file(second, remote_key="same"),
    )
    assert all(result.get("verified") is True for result in results)
    assert all(result.get("state") == "VERIFIED" for result in results)


@pytest.mark.asyncio
async def test_failures_have_machine_readable_state(tmp_path: Path) -> None:
    absent = await UnifiedCloudStorage().upload_file(tmp_path / "missing")
    assert absent.get("error_code") == "not_configured"
    storage = UnifiedCloudStorage(mega_provider=MemoryProvider())
    missing = await storage.upload_file(tmp_path / "missing")
    assert missing.get("error_code") == "file_not_found"
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    for key in ("", "../escape", "bad\nkey"):
        result = await storage.upload_file(source, remote_key=key)
        assert result["success"] is False
        assert result.get("error_code") == "invalid_key"
        download = await storage.download_file(key, tmp_path / "output")
        assert download.get("error_code") == "invalid_key"


@pytest.mark.asyncio
async def test_bound_download_checks_sha_and_reports_provenance(tmp_path: Path) -> None:
    provider = MemoryProvider()
    provider.objects["artifact"] = b"payload"
    storage = UnifiedCloudStorage(mega_provider=provider)
    target = tmp_path / "target"
    digest = hashlib.sha256(b"payload").hexdigest()
    if "provider" not in inspect.signature(storage.download_file).parameters:
        result = await storage.download_file("artifact", target)
    else:
        result = await storage.download_file(
            "artifact", target, provider="mega", expected_size=7, expected_sha256=digest
        )
    assert result.get("verified") is True
    assert result.get("provenance") == "bound"
    assert result.get("sha256") == digest
    assert target.read_bytes() == b"payload"
    wrong = await storage.download_file(
        "artifact", target, provider="mega", expected_sha256=hashlib.sha256(b"another").hexdigest()
    )
    assert wrong["success"] is False
    assert target.read_bytes() == b"payload"


@pytest.mark.asyncio
async def test_source_modified_while_uploading_is_unverified(tmp_path: Path) -> None:
    class MutatingProvider(MemoryProvider):
        async def upload(self, *, local_path: Path, remote_key: str) -> None:
            await super().upload(local_path=local_path, remote_key=remote_key)
            local_path.write_bytes(b"changed")

    source = tmp_path / "source"
    source.write_bytes(b"payload")
    result = await UnifiedCloudStorage(mega_provider=MutatingProvider()).upload_file(source)
    assert result["success"] is False
    assert result.get("state") == "WRITTEN_UNVERIFIED"


@pytest.mark.asyncio
async def test_unsupported_provider_is_skipped_before_safe_fallback(
    tmp_path: Path, fake_http: list[int]
) -> None:
    class GithubProvider(MemoryProvider):
        name = "github_releases"

    provider = GithubProvider()
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    storage = UnifiedCloudStorage(internxt_token=secrets.token_urlsafe(), github_provider=provider)
    result = await storage.upload_file(source)
    assert result["success"] is True
    assert result.get("verified") is True
    assert result["provider"] == "github_releases"
    assert not fake_http


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"",
        b'{"error":"rejected"}',
        b"[]",
        b"{}",
        b'{"id":"","path_lower":"/nexus/artifact"}',
        b'{"id":"file","path_lower":"/wrong"}',
    ],
)
async def test_http_200_invalid_upload_metadata_is_not_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    source = tmp_path / "artifact"
    source.write_bytes(b"payload")
    real_client = httpx.AsyncClient

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/upload"):
            return httpx.Response(200, content=body)
        return httpx.Response(200, content=b"payload")

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    result = await UnifiedCloudStorage(dropbox_token=secrets.token_urlsafe()).upload_file(source)
    assert result["success"] is False
    assert result.get("state") == "WRITTEN_UNVERIFIED"


@pytest.mark.asyncio
async def test_dropbox_conflict_is_not_reported_as_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "artifact"
    source.write_bytes(b"payload")
    real_client = httpx.AsyncClient

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/upload"):
            return httpx.Response(409, json={"id": "file", "path_lower": "/nexus/artifact"})
        return httpx.Response(200, content=b"payload")

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    result = await UnifiedCloudStorage(dropbox_token=secrets.token_urlsafe()).upload_file(source)
    assert result["success"] is False
    assert result.get("state") == "WRITTEN_UNVERIFIED"


@pytest.mark.asyncio
async def test_written_transition_is_visible_before_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Recorder:
        def __init__(self) -> None:
            self.events: list[str] = []

        def info(self, event: str, **details: Any) -> None:
            self.events.append(event)

        def warning(self, event: str, **details: Any) -> None:
            self.events.append(event)

    source = tmp_path / "artifact"
    source.write_bytes(b"payload")
    recorder = Recorder()
    monkeypatch.setattr("nexus_ai_agent.storage.unified_cloud.log", recorder)
    result = await UnifiedCloudStorage(mega_provider=MemoryProvider()).upload_file(source)
    assert result["success"] is True
    assert recorder.events == ["cloud_upload_written", "cloud_upload_ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize("destination_exists", [False, True])
async def test_unbound_download_never_publishes_unverified_content(
    tmp_path: Path, destination_exists: bool
) -> None:
    provider = MemoryProvider()
    provider.objects["artifact"] = b"unverified"
    target = tmp_path / "destination"
    if destination_exists:
        target.write_bytes(b"original")
    result = await UnifiedCloudStorage(mega_provider=provider).download_file("artifact", target)
    if destination_exists:
        assert target.read_bytes() == b"original"
    else:
        assert not target.exists()
    assert result["success"] is False
    assert result.get("verified") is False
    assert result.get("error_code") == "verification_required"
    assert not list(tmp_path.glob(".nagar-download-*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("binding", ["missing_provider", "missing_integrity"])
async def test_download_requires_both_provider_and_integrity_metadata(
    tmp_path: Path, binding: str
) -> None:
    provider = MemoryProvider()
    provider.objects["artifact"] = b"payload"
    target = tmp_path / "destination"
    target.write_bytes(b"original")
    storage = UnifiedCloudStorage(mega_provider=provider)
    if "provider" not in inspect.signature(storage.download_file).parameters:
        result = await storage.download_file("artifact", target)
    elif binding == "missing_provider":
        result = await storage.download_file("artifact", target, expected_size=7)
    else:
        result = await storage.download_file("artifact", target, provider="mega")
    assert target.read_bytes() == b"original"
    assert result["success"] is False
    assert result.get("verified") is False
    assert result.get("error_code") == "verification_required"


@pytest.mark.asyncio
async def test_bound_verified_download_still_atomically_publishes(tmp_path: Path) -> None:
    provider = MemoryProvider()
    provider.objects["artifact"] = b"payload"
    target = tmp_path / "destination"
    target.write_bytes(b"original")
    storage = UnifiedCloudStorage(mega_provider=provider)
    if "provider" not in inspect.signature(storage.download_file).parameters:
        result = await storage.download_file("artifact", target)
    else:
        result = await storage.download_file("artifact", target, provider="mega", expected_size=7)
    assert target.read_bytes() == b"payload"
    assert result["success"] is True
    assert result.get("verified") is True
    assert result.get("provenance") == "bound"
    assert not list(tmp_path.glob(".nagar-download-*"))


@pytest.mark.asyncio
async def test_bound_provider_partial_failure_preserves_destination(tmp_path: Path) -> None:
    class BrokenProvider(MemoryProvider):
        async def download(self, *, remote_key: str, local_path: Path) -> None:
            local_path.write_bytes(b"partial")
            raise ProviderUnavailable("failed")

    target = tmp_path / "destination"
    target.write_bytes(b"original")
    storage = UnifiedCloudStorage(mega_provider=BrokenProvider())
    if "provider" not in inspect.signature(storage.download_file).parameters:
        result = await storage.download_file("artifact", target)
    else:
        result = await storage.download_file("artifact", target, provider="mega", expected_size=7)
    assert result["success"] is False
    assert target.read_bytes() == b"original"
    assert not list(tmp_path.glob(".nagar-download-*"))
