"""Wave 2 — device PWA installer: OPFS/CAS, SQLite WAL, HTTP 206 resume, JS contract."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from nexus_ai_agent.creative.playground_marketplace import appearance_catalog as ac
from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
    CORE_MANDATORY_PACK_ID,
    VALID_DEVICE_PACK_TRANSITIONS,
    ActiveRenderLeaseError,
    CorruptPackError,
    DeviceInstallerError,
    DevicePackInstallState,
    DevicePwaPackInstaller,
    DeviceQuotaExceededError,
    InvalidPackStateTransitionError,
    PubgStyleDeviceResourceGate,
    assert_valid_pack_transition,
    compare_semver,
    validate_pwa_client_js_contract,
)

State = DevicePackInstallState


@pytest.fixture(scope="module")
def catalog() -> ac.AppearanceMarketplaceCatalog:
    return ac.build_default_marketplace_catalog()


@pytest.fixture()
def core_bundle(catalog) -> ac.SignedAppearancePackBundle:
    return catalog.get_pack(CORE_MANDATORY_PACK_ID)


@pytest.fixture()
def device(tmp_path: Path, catalog):
    installer = DevicePwaPackInstaller(
        device_root=tmp_path / "device",
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
    )
    yield installer
    installer.close()


def _install_core(device, core_bundle):
    device.download_pack_chunked(CORE_MANDATORY_PACK_ID, chunk_size_bytes=512)
    return device.get_active_pack_record(CORE_MANDATORY_PACK_ID)


# --- semver / transitions ---------------------------------------------------------


@pytest.mark.parametrize(
    "a,b,expected",
    [("1.0.0", "1.0.0", 0), ("1.0.0", "1.0.1", -1), ("2.0.0", "1.9.9", 1), ("0.9.1", "0.10.0", -1)],
)
def test_compare_semver(a, b, expected) -> None:
    assert compare_semver(a, b) == expected


@pytest.mark.parametrize("bad", ["1.0", "v1.0.0", "1.0.0.0", "a.b.c", ""])
def test_compare_semver_rejects_junk(bad) -> None:
    with pytest.raises(ValueError):
        compare_semver(bad, "1.0.0")


def test_transition_table_is_mapping_proxy() -> None:
    assert not isinstance(VALID_DEVICE_PACK_TRANSITIONS, dict)


@pytest.mark.parametrize(
    "current,target",
    [
        (State.NOT_INSTALLED, State.PLANNED),
        (State.PLANNED, State.DOWNLOADING),
        (State.DOWNLOADING, State.VERIFYING),
        (State.VERIFYING, State.INSTALLED),
        (State.INSTALLED, State.ACTIVE),
        (State.ACTIVE, State.UPDATE_AVAILABLE),
        (State.ACTIVE, State.NOT_INSTALLED),
        (State.DOWNLOADING, State.DOWNLOADING),
    ],
)
def test_assert_valid_pack_transition_accepts(current, target) -> None:
    assert_valid_pack_transition(current, target)


@pytest.mark.parametrize(
    "current,target",
    [
        (State.NOT_INSTALLED, State.ACTIVE),
        (State.ACTIVE, State.VERIFYING),
        (State.INSTALLED, State.DOWNLOADING),
        (State.FAILED, State.ACTIVE),
    ],
)
def test_assert_valid_pack_transition_rejects(current, target) -> None:
    with pytest.raises(InvalidPackStateTransitionError):
        assert_valid_pack_transition(current, target)


def test_assert_valid_pack_transition_rejects_non_enum() -> None:
    with pytest.raises(InvalidPackStateTransitionError):
        assert_valid_pack_transition("ACTIVE", State.ACTIVE)  # type: ignore[arg-type]


# --- zero-write device gate ------------------------------------------------------


def test_gate_reports_install_required_without_writing(tmp_path, catalog) -> None:
    device_root = tmp_path / "fresh_device"
    gate = PubgStyleDeviceResourceGate(
        device_root=device_root,
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
    )
    report = gate.inspect_device_gate()
    assert report.gate_status == "INSTALL_REQUIRED"
    # Zero-write: the gate must not create the device root or any file.
    assert not device_root.exists()
    payload = report.to_dict()
    assert payload["gate_status"] == "INSTALL_REQUIRED"
    assert payload["available_quota_bytes"] > 0


def test_gate_reports_ready_after_install(tmp_path, catalog, core_bundle) -> None:
    device_root = tmp_path / "device"
    with DevicePwaPackInstaller(
        device_root=device_root,
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
    ) as installer:
        installer.download_pack_chunked(CORE_MANDATORY_PACK_ID, chunk_size_bytes=4096)
    gate = PubgStyleDeviceResourceGate(
        device_root=device_root,
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
    )
    report = gate.inspect_device_gate()
    assert report.gate_status == "READY"
    assert report.active_core_version == core_bundle.version
    assert report.network_download_bytes == 0


def test_gate_rejects_bad_quota(tmp_path, catalog) -> None:
    with pytest.raises(DeviceInstallerError):
        PubgStyleDeviceResourceGate(
            device_root=tmp_path / "d",
            catalog=catalog,
            quota_limit_bytes=0,
        )


def test_installer_rejects_bad_quota_and_margin(tmp_path, catalog) -> None:
    with pytest.raises(DeviceInstallerError):
        DevicePwaPackInstaller(
            device_root=tmp_path / "a", catalog=catalog, quota_limit_bytes=0
        )
    with pytest.raises(DeviceInstallerError):
        DevicePwaPackInstaller(
            device_root=tmp_path / "b", catalog=catalog, safety_margin_bytes=-1
        )


# --- download / resume / activate --------------------------------------------------


def test_interrupt_then_resume_reaches_active(device, core_bundle) -> None:
    interrupted = device.download_pack_chunked(
        CORE_MANDATORY_PACK_ID, chunk_size_bytes=512, interrupt_after_chunks=1
    )
    assert interrupted.interrupted is True
    assert interrupted.state is State.DOWNLOADING
    rec = device.get_pack_version_record(CORE_MANDATORY_PACK_ID, core_bundle.version)
    assert rec is not None and rec.state is State.DOWNLOADING

    resumed = device.resume_download(CORE_MANDATORY_PACK_ID)
    assert resumed.interrupted is False
    assert resumed.state is State.ACTIVE
    active = device.get_active_pack_record(CORE_MANDATORY_PACK_ID)
    assert active is not None and active.state is State.ACTIVE


def test_full_download_self_activates(device, core_bundle) -> None:
    report = device.download_pack_chunked(CORE_MANDATORY_PACK_ID, chunk_size_bytes=256)
    assert report.interrupted is False
    assert report.state is State.ACTIVE
    assert device.list_active_packs()


def test_redownload_when_active_refuses(device, core_bundle) -> None:
    _install_core(device, core_bundle)
    with pytest.raises(InvalidPackStateTransitionError):
        device.download_pack_chunked(CORE_MANDATORY_PACK_ID, chunk_size_bytes=512)


def test_download_rejects_bad_chunk_size(device) -> None:
    with pytest.raises(DeviceInstallerError):
        device.download_pack_chunked(CORE_MANDATORY_PACK_ID, chunk_size_bytes=0)
    with pytest.raises(DeviceInstallerError):
        device.download_pack_chunked(CORE_MANDATORY_PACK_ID, interrupt_after_chunks=-1)


def test_quota_exceeded_fails_closed(tmp_path, catalog) -> None:
    with DevicePwaPackInstaller(
        device_root=tmp_path / "device",
        catalog=catalog,
        quota_limit_bytes=1,
    ) as installer:
        with pytest.raises(DeviceQuotaExceededError):
            installer.download_pack_chunked(CORE_MANDATORY_PACK_ID, chunk_size_bytes=512)


def test_corrupt_part_bytes_quarantine_pack(device, core_bundle, tmp_path) -> None:
    device.download_pack_chunked(
        CORE_MANDATORY_PACK_ID, chunk_size_bytes=512, interrupt_after_chunks=1
    )
    parts = list(device.parts_dir.glob("*.part"))
    assert parts
    target = parts[0]
    data = bytearray(target.read_bytes())
    data[0] ^= 0xFF
    target.write_bytes(bytes(data))
    with pytest.raises(CorruptPackError):
        device.verify_and_activate_pack(core_bundle)
    rec = device.get_pack_version_record(CORE_MANDATORY_PACK_ID, core_bundle.version)
    assert rec is not None and rec.state is State.CORRUPT


def test_read_verified_cas_blob_detects_tamper(device, core_bundle) -> None:
    _install_core(device, core_bundle)
    asset = core_bundle.assets[0]
    blob = device.cas_dir / asset.content_hash
    raw = blob.read_bytes()
    blob.write_bytes(raw + b"x")
    with pytest.raises(CorruptPackError):
        device.read_verified_cas_blob(asset.content_hash)


def test_read_verified_cas_blob_missing_raises(device) -> None:
    with pytest.raises(CorruptPackError):
        device.read_verified_cas_blob("f" * 64)


# --- uninstall & leases ------------------------------------------------------------


def test_core_pack_cannot_be_uninstalled(device, core_bundle) -> None:
    _install_core(device, core_bundle)
    with pytest.raises(DeviceInstallerError):
        device.uninstall_pack(CORE_MANDATORY_PACK_ID)


def test_uninstall_optional_pack(device, catalog) -> None:
    optional = next(pid for pid in ac.CANONICAL_PACK_IDS if pid != CORE_MANDATORY_PACK_ID)
    device.download_pack_chunked(optional, chunk_size_bytes=512)
    rec = device.get_active_pack_record(optional)
    assert rec is not None and rec.state is State.ACTIVE
    device.uninstall_pack(optional)
    assert device.get_active_pack_record(optional) is None


def test_lease_blocks_uninstall_then_release_allows_it(device, core_bundle, catalog) -> None:
    optional = next(pid for pid in ac.CANONICAL_PACK_IDS if pid != CORE_MANDATORY_PACK_ID)
    device.download_pack_chunked(optional, chunk_size_bytes=512)
    rec = device.get_active_pack_record(optional)
    assert rec is not None
    lease = device.acquire_render_lease(
        optional, rec.version, lease_owner="intent:test", ttl_seconds=300
    )
    assert device.has_active_lease(optional)
    with pytest.raises(ActiveRenderLeaseError):
        device.uninstall_pack(optional)
    device.release_render_lease(lease.lease_id)
    assert not device.has_active_lease(optional)
    device.uninstall_pack(optional)
    assert device.get_active_pack_record(optional) is None


def test_expired_lease_does_not_block_uninstall(device, catalog) -> None:
    optional = next(pid for pid in ac.CANONICAL_PACK_IDS if pid != CORE_MANDATORY_PACK_ID)
    device.download_pack_chunked(optional, chunk_size_bytes=512)
    rec = device.get_active_pack_record(optional)
    assert rec is not None
    lease = device.acquire_render_lease(
        optional,
        rec.version,
        lease_owner="intent:test",
        ttl_seconds=10,
        now_epoch_s=1_000_000,
    )
    assert not device.has_active_lease(optional, now_epoch_s=1_000_100)
    device.uninstall_pack(optional, now_epoch_s=1_000_100)
    assert device.get_active_pack_record(optional) is None


def test_acquire_lease_rejects_bad_args(device, core_bundle) -> None:
    _install_core(device, core_bundle)
    rec = device.get_active_pack_record(CORE_MANDATORY_PACK_ID)
    assert rec is not None
    with pytest.raises(DeviceInstallerError):
        device.acquire_render_lease(
            CORE_MANDATORY_PACK_ID, rec.version, lease_owner="  ", ttl_seconds=10
        )
    with pytest.raises(DeviceInstallerError):
        device.acquire_render_lease(
            CORE_MANDATORY_PACK_ID, rec.version, lease_owner="x", ttl_seconds=0
        )
    with pytest.raises(DeviceInstallerError):
        device.acquire_render_lease(
            CORE_MANDATORY_PACK_ID, "9.9.9", lease_owner="x", ttl_seconds=10
        )


# --- garbage collection -----------------------------------------------------------


def test_gc_deletes_unreferenced_blobs(device, core_bundle) -> None:
    _install_core(device, core_bundle)
    stray = device.cas_dir / ("deadbeef" * 8)
    stray.write_bytes(b"orphan")
    report = device.garbage_collect_cas()
    assert not stray.exists()
    assert "deadbeef" * 8 in report.deleted_hashes
    assert report.reclaimed_bytes == len(b"orphan")
    assert report.retained_hashes


def test_gc_report_fields(device, core_bundle) -> None:
    _install_core(device, core_bundle)
    report = device.garbage_collect_cas()
    assert report.retained_hashes
    assert isinstance(report.deleted_hashes, tuple)
    assert isinstance(report.reclaimed_bytes, int)


# --- JS contract validator ---------------------------------------------------------


def test_pwa_client_js_contract_valid() -> None:
    report = validate_pwa_client_js_contract()
    assert report.valid, report.problems
    assert report.byte_size > 0
    assert hashlib.sha256(Path(report.js_path).read_bytes()).hexdigest() == report.sha256
    assert {"PubgResourceGateController", "OpfsPackInstaller", "PrometheusPlaygroundClient"} <= set(
        report.exported_symbols
    )


def test_pwa_client_js_contract_missing_file(tmp_path) -> None:
    report = validate_pwa_client_js_contract(tmp_path / "nope.js")
    assert not report.valid
    assert report.byte_size == 0
    assert report.problems == ("JS module file does not exist",)


def test_pwa_client_js_contract_rejects_broken_js(tmp_path) -> None:
    js = tmp_path / "broken.js"
    js.write_text("export class PubgResourceGateController { const x = ; ({", encoding="utf-8")
    report = validate_pwa_client_js_contract(js)
    assert not report.valid
    assert report.problems


def test_pwa_client_js_contract_rejects_unsafe_sink(tmp_path) -> None:
    js = tmp_path / "unsafe.js"
    source = Path(
        "src/nexus_ai_agent/web/static/js/studio_resource_pack_pwa_client.js"
    ).read_text(encoding="utf-8")
    js.write_text(source.replace("indexedDB", "indexedDB; el.innerHTML=x", 1), encoding="utf-8")
    report = validate_pwa_client_js_contract(js)
    assert not report.valid
    assert any("innerHTML" in problem for problem in report.problems)


# --- misc receipts -----------------------------------------------------------------


def test_download_progress_report_to_dict(device, core_bundle) -> None:
    report = device.download_pack_chunked(
        CORE_MANDATORY_PACK_ID, chunk_size_bytes=4096, interrupt_after_chunks=1
    )
    payload = report.to_dict()
    assert payload["pack_id"] == CORE_MANDATORY_PACK_ID
    assert payload["interrupted"] is True
    assert payload["range_headers_requested"]


def test_pack_record_to_dict(device, core_bundle) -> None:
    _install_core(device, core_bundle)
    rec = device.get_active_pack_record(CORE_MANDATORY_PACK_ID)
    assert rec is not None
    payload = rec.to_dict()
    assert payload["state"] == "ACTIVE"
    assert payload["merkle_root"] == core_bundle.merkle_root


def test_gate_report_to_dict(tmp_path, catalog) -> None:
    gate = PubgStyleDeviceResourceGate(
        device_root=tmp_path / "d2",
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
    )
    payload = gate.inspect_device_gate().to_dict()
    assert set(payload) >= {
        "gate_status",
        "core_pack_id",
        "required_core_version",
        "quota_limit_bytes",
        "available_quota_bytes",
    }
