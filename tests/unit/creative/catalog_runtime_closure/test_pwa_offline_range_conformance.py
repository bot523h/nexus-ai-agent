"""Unit tests for ``creative.catalog_runtime_closure.pwa_offline_range_conformance``.

The five offline-PWA scenarios run end to end against the real shipped
``sw.js``/client/manifest bytes; every helper's refusal path (malformed range
header, coverage audit, LRU planner, shell parser, install rejection, worker
guards, unknown/crashing scenario, aborted resume loop) is exercised directly.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from nexus_ai_agent.creative.catalog_runtime_closure import pwa_offline_range_conformance as pwa
from nexus_ai_agent.creative.playground_marketplace import appearance_catalog as ac
from nexus_ai_agent.creative.playground_marketplace import device_pwa_installer as dpi

SCENARIOS = pwa.PWA_SCENARIO_IDS
ORIGIN = "https://studio.invalid"


@pytest.fixture(scope="module")
def catalog() -> ac.AppearanceMarketplaceCatalog:
    return ac.build_default_marketplace_catalog()


@pytest.fixture(scope="module")
def core(catalog: ac.AppearanceMarketplaceCatalog) -> Any:  # noqa: ANN401 - SignedAppearancePackBundle
    return catalog.get_pack(dpi.CORE_MANDATORY_PACK_ID)


@pytest.fixture(scope="module")
def contract() -> pwa.ServiceWorkerShellContract:
    return pwa.parse_service_worker_shell(pwa._SW_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def report(tmp_path_factory: pytest.TempPathFactory) -> Iterator[pwa.PwaConformanceReport]:
    ticks = iter(range(0, 10**12, 1_000))
    yield pwa.run_pwa_conformance(
        workspace=tmp_path_factory.mktemp("pwa"), clock_ns=lambda: next(ticks, 10**12)
    )


def _record(asset: str = "a.bin", **changes: Any) -> pwa.RangeRequestRecord:  # noqa: ANN401
    base: dict[str, Any] = dict(
        asset_id=asset,
        range_header="bytes=0-3",
        start_byte=0,
        end_byte=3,
        total_size=4,
        status_code=206,
        content_range="bytes 0-3/4",
        slice_sha256="00" * 32,
        slice_sha256_verified=True,
        payload_bytes=4,
    )
    base.update(changes)
    return pwa.RangeRequestRecord(**base)


# --------------------------------------------------------------------------- #
# The five scenarios
# --------------------------------------------------------------------------- #


def test_catalog_lists_the_five_scenarios() -> None:
    assert len(SCENARIOS) == 5 and len(set(SCENARIOS)) == 5
    assert set(SCENARIOS) == set(pwa._SCENARIO_RUNNERS)
    assert pwa.DropInjectingRangeStreamer is pwa.FaultInjectingRangeStreamer
    assert pwa._DROP_FRACTIONS == (0.37, 0.81) and pwa._CHUNK_BYTES == 256
    assert pwa._QUOTA_BYTES == 64 * 1024 * 1024


def test_all_five_scenarios_pass_against_the_shipped_shell(report: Any) -> None:  # noqa: ANN401
    assert [r.scenario_id for r in report.results] == list(SCENARIOS)
    assert report.all_passed and report.passed_count == 5 and report.total_count == 5
    assert report.shell.client_js_valid and report.shell.shell_url_count == 12
    assert len(report.shell.sw_sha256) == 64
    assert report.composite_sha256.startswith("329fc8335abd5df7")
    assert all(r.violations == () and r.passed for r in report.results)
    assert all(r.elapsed_ns == 1_000 for r in report.results)
    assert report.elapsed_ns == 1_000 * 11  # 12 clock reads: start, 2 per scenario, end
    for r in report.results:
        d = r.to_dict()
        assert d["passed"] is True and d["violations"] == []
        assert d["checks"] == dict(sorted(r.checks.items()))
        assert isinstance(r.checks, MappingProxyType)
        assert all(math.isfinite(v) for v in r.checks.values())
    gate, drop, corrupt, quota, offline = report.results
    assert gate.checks["network_download_bytes_before"] == float(7761)
    assert gate.checks["gate_ready_after_install"] == 1.0
    assert drop.checks["attempts"] == 3.0 and drop.checks["drops"] == 2.0
    assert drop.checks["drop_near_37pct"] == 2871.0 and drop.checks["drop_near_81pct"] == 6286.0
    assert drop.checks["no_byte_requested_twice"] == 7761.0
    assert corrupt.checks["corrupt_slice_was_internally_consistent"] == 1.0
    assert corrupt.checks["retry_activated"] == 1.0
    assert quota.checks["pinned_never_evicted"] == 1.0
    assert quota.checks["impossible_quota_fails_closed"] == 1.0
    assert offline.checks["shell_urls"] == 12.0 and offline.checks["shell_excludes_api"] == 1.0
    assert offline.checks["offline_deep_link_falls_back_to_shell"] == 1.0


def test_report_is_reproducible_and_serialisable(report: Any, tmp_path: Any) -> None:  # noqa: ANN401
    again = pwa.run_pwa_conformance(workspace=tmp_path / "again")
    assert again.composite_sha256 == report.composite_sha256
    h = hashlib.sha256()
    h.update(report.shell.sw_sha256.encode())
    h.update(report.shell.client_js_sha256.encode())
    h.update(report.shell.manifest_sha256.encode())
    for r in report.results:
        body = r.digest_sha256.encode()
        h.update(len(body).to_bytes(8, "big"))
        h.update(body)
    assert h.hexdigest() == report.composite_sha256
    d = report.to_dict()
    assert d["schema"] == "creative.pwa-conformance/1"
    assert d["all_passed"] is True and d["passed_count"] == 5 and d["total_count"] == 5
    assert d["shell"]["shell_url_count"] == 12 and d["shell"]["client_js_valid"] is True
    assert [s["scenario_id"] for s in d["scenarios"]] == list(SCENARIOS)
    assert json.loads(json.dumps(d))["composite_sha256"] == report.composite_sha256
    # A subset run is accepted and the composite differs.
    subset = pwa.run_pwa_conformance(workspace=tmp_path / "subset", scenarios=SCENARIOS[:1])
    assert subset.total_count == 1 and subset.all_passed
    assert subset.composite_sha256 != report.composite_sha256
    assert subset.results[0].digest_sha256 == report.results[0].digest_sha256


def test_unknown_or_crashing_scenario_fails_closed(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    with pytest.raises(pwa.PwaConformanceError, match="unknown PWA scenario 'NOPE'"):
        pwa.run_pwa_conformance(workspace=tmp_path, scenarios=("NOPE",))  # type: ignore[arg-type]

    def boom(_workspace: Path, _checks: pwa._Checks) -> str:
        raise RuntimeError("scenario exploded")

    monkeypatch.setitem(pwa._SCENARIO_RUNNERS, SCENARIOS[0], boom)
    failed = pwa.run_pwa_conformance(workspace=tmp_path / "crash", scenarios=SCENARIOS[:1])
    assert not failed.all_passed and failed.passed_count == 0
    (result,) = failed.results
    assert result.violations == ("RuntimeError: scenario exploded",)
    assert result.detail == "scenario raised" and result.checks == {}
    assert failed.to_dict()["scenarios"][0]["violations"] == ["RuntimeError: scenario exploded"]


def test_connection_drop_scenario_reports_an_aborted_or_unpersisted_resume(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    # Eight drop points but only six attempts: the download never completes.
    monkeypatch.setattr(pwa, "_DROP_FRACTIONS", (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8))
    checks = pwa._Checks()
    detail = pwa._scenario_connection_drop(tmp_path / "never", checks)
    assert detail == "download did not complete"
    assert checks.violations == ["the download never completed after the drops"]
    assert "attempts" not in checks.values
    # The installer loses its DOWNLOADING record after a drop: fail closed.
    checks = pwa._Checks()
    monkeypatch.setattr(
        dpi.DevicePwaPackInstaller, "get_pack_version_record", lambda self, *a, **k: None
    )
    detail = pwa._scenario_connection_drop(tmp_path / "lost", checks)
    assert "pack is not DOWNLOADING after a connection drop" in checks.violations
    assert detail == "download did not complete"


# --------------------------------------------------------------------------- #
# Range streamer + coverage audit
# --------------------------------------------------------------------------- #


def test_fault_injecting_streamer_drops_corrupts_and_records(
    catalog: ac.AppearanceMarketplaceCatalog,
    core: Any,  # noqa: ANN401
) -> None:
    victim = core.assets[0].asset_id
    other = core.assets[-1].asset_id
    streamer = pwa.FaultInjectingRangeStreamer(
        ac.HttpRangeSliceStreamer(catalog), drop_after_bytes=(768,), corrupt=(victim, 1)
    )
    chunk = streamer.stream_range(core.pack_id, victim, "bytes=0-255")
    assert chunk.status_code == 206 and chunk.content_range.startswith("bytes 0-255/")
    assert streamer.bytes_served == 256 and len(streamer.records) == 1
    assert streamer.records[0].slice_sha256_verified and not streamer.records[0].corrupted
    # Second slice of the victim: one byte flipped, slice hash recomputed (so
    # the slice itself is consistent) and flagged in the record.
    rotten = streamer.stream_range(core.pack_id, victim, "bytes=256-511")
    assert streamer.records[1].corrupted and streamer.records[1].slice_sha256_verified
    assert (
        rotten.payload
        != ac.HttpRangeSliceStreamer(catalog)
        .stream_range(core.pack_id, victim, "bytes=256-511")
        .payload
    )
    assert pwa.hmac_compare_sha256(rotten.payload, rotten.slice_sha256)
    assert not pwa.hmac_compare_sha256(rotten.payload, "00" * 32)
    # A different asset is never corrupted; its per-asset chunk counter is its own.
    streamer.stream_range(core.pack_id, other, "bytes=0-255")
    assert not streamer.records[2].corrupted and streamer.bytes_served == 768
    # 768 bytes served >= the 768 threshold: the connection drops before anything is served.
    with pytest.raises(pwa.PwaConnectionDrop, match="dropped after 768 bytes"):
        streamer.stream_range(core.pack_id, other, "bytes=256-511")
    assert streamer.dropped_at_bytes == [768] and len(streamer.records) == 3
    with pytest.raises(pwa.PwaConformanceError, match="malformed range header 'bytes=0-'"):
        streamer.stream_range(core.pack_id, other, "bytes=0-")
    assert issubclass(pwa.PwaConnectionDrop, ConnectionError)
    assert issubclass(pwa.PwaQuotaExceededError, pwa.PwaConformanceError)


def test_range_coverage_audit_flags_every_kind_of_discontinuity() -> None:
    assert pwa._range_coverage_problems([]) == ()
    assert pwa._range_coverage_problems([_record()]) == ()
    two = [
        _record(end_byte=1, content_range="bytes 0-1/4", payload_bytes=2),
        _record(start_byte=2, end_byte=3, content_range="bytes 2-3/4", payload_bytes=2),
    ]
    assert pwa._range_coverage_problems(two) == ()
    gap = [_record(start_byte=1, end_byte=3, content_range="bytes 1-3/4", payload_bytes=3)]
    assert pwa._range_coverage_problems(gap) == (
        "a.bin: range starts at 1, expected 0 (re-download or gap)",
    )
    bad_status = [_record(status_code=200)]
    assert pwa._range_coverage_problems(bad_status) == ("a.bin: expected HTTP 206, got 200",)
    bad_range = [_record(content_range="bytes 0-3/5")]
    assert pwa._range_coverage_problems(bad_range) == (
        "a.bin: Content-Range 'bytes 0-3/5' != 'bytes 0-3/4'",
    )
    bad_sha = [_record(slice_sha256_verified=False)]
    assert pwa._range_coverage_problems(bad_sha) == ("a.bin: slice SHA-256 did not verify",)
    bad_len = [_record(payload_bytes=3)]
    assert pwa._range_coverage_problems(bad_len) == (
        "a.bin: payload length disagrees with the range",
    )
    short = [_record(end_byte=2, content_range="bytes 0-2/4", payload_bytes=3)]
    assert pwa._range_coverage_problems(short) == ("a.bin: ranges cover 3 of 4 bytes",)
    # Assets are audited independently and in sorted order.
    mixed = [
        _record("b.bin"),
        _record(
            start_byte=1, end_byte=3, content_range="bytes 1-3/4", payload_bytes=3, asset_id="a.bin"
        ),
    ]
    problems = pwa._range_coverage_problems(mixed)
    assert problems[0].startswith("a.bin: range starts at 1") and len(problems) == 1


# --------------------------------------------------------------------------- #
# Pinned LRU eviction planner
# --------------------------------------------------------------------------- #


def test_pinned_lru_eviction_planner_respects_pins_and_recency() -> None:
    blobs = (
        pwa.CasBlobUsage("old", 2000, 10),
        pwa.CasBlobUsage("pinned-old", 1000, 1),
        pwa.CasBlobUsage("new", 3000, 20),
        pwa.CasBlobUsage("mid", 1500, 15),
    )
    plan = pwa.plan_pinned_lru_eviction(blobs, quota_limit_bytes=4300, pinned_hashes={"pinned-old"})
    assert plan.used_bytes == 7500 and plan.evicted_hashes() == ("old", "mid")
    assert plan.reclaimed_bytes == 3500 and plan.used_after_bytes == 4000 <= plan.quota_limit_bytes
    assert [b.content_hash for b in plan.retained_pinned] == ["pinned-old"]
    assert [b.content_hash for b in plan.retained_unpinned] == ["new"]
    d = plan.to_dict()
    assert d["evicted"] == ["old", "mid"] and d["used_after_bytes"] == 4000
    assert d["retained_pinned"] == ["pinned-old"] and d["quota_limit_bytes"] == 4300
    # Nothing to do when usage already fits: no eviction, nothing to iterate.
    idle = pwa.plan_pinned_lru_eviction(blobs, quota_limit_bytes=10_000, pinned_hashes=frozenset())
    assert idle.evicted == () and idle.reclaimed_bytes == 0 and idle.used_after_bytes == 7500
    assert len(idle.retained_unpinned) == 4 and idle.retained_pinned == ()
    # Everything pinned and exactly within quota: nothing is ever a candidate.
    all_pinned = pwa.plan_pinned_lru_eviction(
        blobs, quota_limit_bytes=7500, pinned_hashes={b.content_hash for b in blobs}
    )
    assert all_pinned.evicted == () and len(all_pinned.retained_pinned) == 4
    assert all_pinned.retained_unpinned == () and all_pinned.used_after_bytes == 7500
    # The least recently used *unpinned* blob goes first even if a pinned blob is older.
    single = pwa.plan_pinned_lru_eviction(
        blobs, quota_limit_bytes=7400, pinned_hashes={"pinned-old"}
    )
    assert single.evicted_hashes() == ("old",) and single.used_after_bytes == 5500
    # Pins alone above quota: refuse rather than evict them.
    with pytest.raises(pwa.PwaQuotaExceededError, match="pinned bytes 1000 exceed quota 500"):
        pwa.plan_pinned_lru_eviction(blobs, quota_limit_bytes=500, pinned_hashes={"pinned-old"})
    with pytest.raises(pwa.PwaConformanceError, match="non-negative"):
        pwa.plan_pinned_lru_eviction(blobs, quota_limit_bytes=-1, pinned_hashes=set())
    with pytest.raises(pwa.PwaConformanceError, match="duplicate content hash"):
        pwa.plan_pinned_lru_eviction(
            (blobs[0], pwa.CasBlobUsage("old", 1, 2)), quota_limit_bytes=10, pinned_hashes=set()
        )
    with pytest.raises(AttributeError):
        blobs[0].size_bytes = 1  # type: ignore[misc]
    with pytest.raises(AttributeError):
        plan.evicted = ()  # type: ignore[misc]


def test_write_blob_is_content_addressed(tmp_path: Path) -> None:
    usage = pwa._write_blob(tmp_path / "cas", b"payload")
    assert usage.content_hash == hashlib.sha256(b"payload").hexdigest()
    assert usage.size_bytes == 7 and usage.last_access_epoch_s == 0
    assert (tmp_path / "cas" / usage.content_hash).read_bytes() == b"payload"


# --------------------------------------------------------------------------- #
# Service-worker shell contract + emulator
# --------------------------------------------------------------------------- #


def test_shell_contract_is_parsed_from_the_real_worker(
    contract: pwa.ServiceWorkerShellContract,
) -> None:
    assert contract.shell_urls and all(u.startswith("/studio/") for u in contract.shell_urls)
    assert "/studio/" in contract.shell_urls and len(contract.shell_urls) == 12
    assert not any(u.startswith("/api/") for u in contract.shell_urls)
    assert contract.same_origin_only and contract.get_only and contract.studio_scope_only
    assert contract.falls_back_to_shell and contract.deletes_stale_caches
    assert contract.network_only_paths and all(
        p.startswith("/studio/") for p in contract.network_only_paths
    )
    d = contract.to_dict()
    assert d["shell_urls"] == list(contract.shell_urls) and d["get_only"] is True
    with pytest.raises(pwa.PwaConformanceError, match="does not declare a SHELL array"):
        pwa.parse_service_worker_shell("const OTHER = [];")
    minimal = pwa.parse_service_worker_shell(
        'const SHELL = ["/studio/", "/studio/app.js", "https://cdn.example/x.js"];'
    )
    assert minimal.shell_urls == ("/studio/", "/studio/app.js")
    assert not minimal.same_origin_only and not minimal.get_only and not minimal.studio_scope_only
    assert not minimal.falls_back_to_shell and not minimal.deletes_stale_caches
    assert minimal.network_only_paths == ()
    guarded = pwa.parse_service_worker_shell(
        'const SHELL = ["/studio/"]; if (url.origin !== self.location.origin) return;'
        ' if (request.method !== "GET") return; if (url.pathname === "/studio/sw.js") return;'
        ' if (url.pathname === "/studio/api/session") return;'
        ' if (url.pathname.startsWith("/studio/")) {} caches.match("/studio/");'
        " caches.delete(key); key !== CACHE;"
    )
    assert guarded.network_only_paths == ("/studio/api/session", "/studio/sw.js")
    assert guarded.same_origin_only and guarded.get_only and guarded.studio_scope_only
    assert guarded.falls_back_to_shell and guarded.deletes_stale_caches
    with pytest.raises(AttributeError):
        contract.get_only = False  # type: ignore[misc]


def test_served_asset_resolves_the_studio_url_space(
    contract: pwa.ServiceWorkerShellContract,
) -> None:
    assert pwa._served_asset("/api/x") is None
    root = pwa._served_asset("/studio/")
    assert root is not None and root.url == "/studio/"
    assert pwa._served_asset("/studio/app.js/") is not None
    assert pwa._served_asset("/studio/nope.js") is None
    assert pwa._served_asset("/studio/js/studio_resource_pack_pwa_client.js") is not None
    assert contract.shell_urls and all(
        pwa._served_asset(u) is not None for u in contract.shell_urls
    )


def test_offline_emulator_installs_activates_and_routes(
    contract: pwa.ServiceWorkerShellContract,
) -> None:
    em = pwa.OfflineServiceWorkerEmulator(contract, build_id="b1")
    em.install()
    assert set(em.cache) == set(contract.shell_urls)
    em.activate(stale=("nagar-shell-old", "nagar-shell-b1", "other"))
    assert em.stale_caches_deleted == ["nagar-shell-old"]
    assert em.cache_name == "nagar-shell-b1"
    # Routing guards.
    assert em.handles(f"{ORIGIN}/studio/") and em.handles(f"{ORIGIN}/studio/deep/link")
    assert not em.handles(f"{ORIGIN}/studio/", method="POST")
    assert not em.handles("http://studio.invalid/studio/")
    assert not em.handles("ftp://studio.invalid/studio/")
    assert not em.handles("https://other.invalid/studio/")
    assert not em.handles(f"{ORIGIN}/api/session")
    assert not em.handles(f"{ORIGIN}/studio/sw.js")
    assert em.handles(f"{ORIGIN}/studio/sw.js") is False
    lenient = pwa.OfflineServiceWorkerEmulator(
        replace(contract, same_origin_only=False, studio_scope_only=False, get_only=False)
    )
    assert lenient.handles("https://other.invalid/studio/")
    assert lenient.handles("https://other.invalid/other/path")
    assert lenient.handles(f"{ORIGIN}/studio/", method="POST")
    assert lenient.handles("not-a-url", method="POST")
    assert em.handles(f"{ORIGIN}/studio/", method="POST") is False
    # Offline fetch: cache hit, deep-link fallback to the shell, passthrough.
    hit = em.fetch(f"{ORIGIN}/studio/app.js", online=False)
    assert hit is not None and hit.url == "/studio/app.js" and hit.content_type == "app.js"
    fallback = em.fetch(f"{ORIGIN}/studio/projects/42", online=False)
    assert fallback is not None and fallback.url == "/studio/"
    assert em.fetch(f"{ORIGIN}/api/session", online=False) is None
    assert em.network_requests[-1] == f"{ORIGIN}/api/session"
    strict = pwa.OfflineServiceWorkerEmulator(
        replace(contract, falls_back_to_shell=False), build_id="x"
    )
    strict.install()
    assert strict.fetch(f"{ORIGIN}/studio/projects/42", online=False) is None
    # Online fetch: network-first, refreshing only shell entries.
    em.fetch(f"{ORIGIN}/studio/app.js", online=True)
    assert em.network_requests[-1] == f"{ORIGIN}/studio/app.js"
    assert em.fetch(f"{ORIGIN}/studio/projects/42", online=True) is None
    assert em.fetch(f"{ORIGIN}/studio/icon.svg", online=True) is not None
    assert "/studio/icon.svg" in em.cache


def test_emulator_install_rejects_a_shell_url_that_is_not_served() -> None:
    broken = pwa.ServiceWorkerShellContract(
        shell_urls=("/studio/", "/studio/missing.js"),
        network_only_paths=(),
        same_origin_only=True,
        get_only=True,
        studio_scope_only=True,
        falls_back_to_shell=True,
        deletes_stale_caches=True,
    )
    em = pwa.OfflineServiceWorkerEmulator(broken)
    with pytest.raises(
        pwa.PwaConformanceError, match=r"install would reject: missing \['/studio/missing.js'\]"
    ):
        em.install()


# --------------------------------------------------------------------------- #
# Checks accumulator
# --------------------------------------------------------------------------- #


def test_checks_accumulator_records_values_and_violations() -> None:
    checks = pwa._Checks()
    checks.require("ok", True, problem="never")
    checks.require("measured", True, value=0.5, problem="never")
    checks.require("failed", False, problem="something broke")
    checks.note("noted", 2)
    checks.extend_problems(("a", "b"))
    assert checks.values == {"ok": 1.0, "measured": 0.5, "failed": 0.0, "noted": 2.0}
    assert checks.violations == ["something broke", "a", "b"]
    result = pwa._result(SCENARIOS[0], checks, "detail", 7)
    assert not result.passed and result.elapsed_ns == 7
    assert isinstance(result.checks, MappingProxyType)
    canonical = json.dumps(
        {
            "scenario_id": SCENARIOS[0],
            "checks": {k: format(v, ".17g") for k, v in sorted(checks.values.items())},
            "violations": ["something broke", "a", "b"],
            "detail": "detail",
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode()
    assert hashlib.sha256(canonical).hexdigest() == result.digest_sha256
    passing = pwa._result(SCENARIOS[1], pwa._Checks(), "", 0)
    assert passing.passed and passing.to_dict()["checks"] == {}
    empty = pwa.PwaConformanceReport(
        results=(), shell=pwa.PwaShellFingerprint("a", "b", "c", True, 0)
    )
    assert not empty.all_passed and empty.passed_count == 0 and empty.total_count == 0
    assert empty.to_dict()["scenarios"] == []
