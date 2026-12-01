"""Unit tests for ``creative.catalog_runtime_closure.omega_atlas_unified_dispatcher``.

The 21-kernel OMEGA/ATLAS portfolio is verified end to end, the registry is
checked for identity/determinism, and the dispatcher's refusal paths (empty
registry, key/id mismatch, unknown kernel, crashing verifier, non-finite
metrics) are proven to fail closed with a stable, content-addressed digest.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from collections.abc import Callable
from dataclasses import replace
from types import MappingProxyType, ModuleType
from typing import Any

import pytest

from nexus_ai_agent.creative.catalog_runtime_closure import omega_atlas_unified_dispatcher as od

ATLAS = "nexus_ai_agent.creative.atlas"
AUDIO = "nexus_ai_agent.creative.audio_engine"
COMPOSITION = "nexus_ai_agent.creative.composition"


class _Clock:
    def __init__(self) -> None:
        self.now = 0

    def __call__(self) -> int:
        self.now += 250
        return self.now


def _fake_clock() -> Callable[[], int]:
    c = _Clock()
    return c


@pytest.fixture(scope="module")
def dispatcher() -> od.OmegaAtlasScientificDispatcher:
    return od.OmegaAtlasScientificDispatcher()


@pytest.fixture(scope="module")
def portfolio(dispatcher: od.OmegaAtlasScientificDispatcher) -> od.ScientificPortfolioReport:
    return dispatcher.verify_all()


def _failed_kernels(report: od.ScientificPortfolioReport) -> str:
    """Name every failed kernel with its verdict detail and measured metrics.

    The parity matrix surfaces failures only through the assertion message, so
    the message has to carry the diagnosis: which kernel, why, with what numbers.
    """
    return "; ".join(
        f"{r.kernel_id} | {r.detail} | {dict(r.metrics)}" for r in report.results if not r.passed
    )


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #


def test_registry_lists_exactly_21_kernels_over_three_families(dispatcher: Any) -> None:
    ids = dispatcher.kernel_ids()
    assert len(ids) == 21 and len(set(ids)) == 21
    assert ids == tuple(sorted(ids)) == od.SCIENTIFIC_KERNEL_IDS
    assert set(od.DEFAULT_SCIENTIFIC_REGISTRY) == set(ids)
    assert isinstance(dispatcher.registry, MappingProxyType)
    assert len({spec.family for spec in dispatcher.registry.values()}) == 3
    paths = dispatcher.module_paths()
    assert len(paths) == 21 and len(set(paths)) >= 3
    assert all(p.startswith("nexus_ai_agent.creative.") for p in paths)
    assert any(p.startswith(ATLAS) for p in paths)
    assert any(p.startswith(AUDIO) for p in paths)
    assert any(p.startswith(COMPOSITION) for p in paths)
    for spec in dispatcher.registry.values():
        assert spec.invariant and callable(spec.verifier)
        assert spec.kernel_id.replace("_", ".") or spec.kernel_id
    with pytest.raises(od.ScientificDispatcherError, match="unknown scientific kernel 'nope'"):
        dispatcher.spec("nope")
    with pytest.raises(od.ScientificDispatcherError, match="unknown scientific kernel"):
        dispatcher.import_kernel("nope")


def test_registry_refuses_an_empty_or_mismatched_registry() -> None:
    with pytest.raises(od.ScientificDispatcherError, match="must not be empty"):
        od.OmegaAtlasScientificDispatcher(registry={})
    spec = next(iter(od.DEFAULT_SCIENTIFIC_REGISTRY.values()))
    with pytest.raises(od.ScientificDispatcherError, match="does not match spec id"):
        od.OmegaAtlasScientificDispatcher(registry={"wrong-key": spec})
    single = od.OmegaAtlasScientificDispatcher(registry={spec.kernel_id: spec})
    assert single.kernel_ids() == (spec.kernel_id,)
    assert single.portfolio_sha256() != od.OmegaAtlasScientificDispatcher().portfolio_sha256()


def test_import_kernel_returns_the_real_module(dispatcher: Any) -> None:
    for kernel_id in dispatcher.kernel_ids():
        module = dispatcher.import_kernel(kernel_id)
        assert isinstance(module, ModuleType)
        assert module.__name__ == dispatcher.spec(kernel_id).module_path
        assert dispatcher.spec(kernel_id).module_path in sys.modules


def test_portfolio_identity_digest_is_deterministic_and_content_addressed() -> None:
    a, b = od.OmegaAtlasScientificDispatcher(), od.OmegaAtlasScientificDispatcher()
    assert a.portfolio_sha256() == b.portfolio_sha256()
    h = hashlib.sha256()
    for spec in a.registry.values():
        h.update(
            od.canonical_verification_bytes(
                spec.kernel_id, spec.module_path, spec.family, spec.invariant, True, {}, ""
            )
        )
    assert a.portfolio_sha256() == h.hexdigest()
    assert len(a.portfolio_sha256()) == 64
    d = a.to_dict()
    assert d["schema"] == "creative.scientific-dispatcher/1"
    assert d["portfolio_sha256"] == a.portfolio_sha256()
    assert [k["kernel_id"] for k in d["kernels"]] == list(a.kernel_ids())
    assert set(d["kernels"][0]) == {"kernel_id", "module_path", "family", "invariant"}
    assert a.describe() == json.dumps(d, sort_keys=True, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #


def test_every_kernel_verifies_and_the_portfolio_is_reproducible(portfolio: Any) -> None:
    assert portfolio.total_count == 21 and portfolio.passed_count == 21, _failed_kernels(portfolio)
    assert portfolio.all_passed and portfolio.failed_kernel_ids == (), _failed_kernels(portfolio)
    assert portfolio.passed_kernel_ids == od.SCIENTIFIC_KERNEL_IDS
    # Reproducible across dispatchers in the same environment (the digest binds
    # measured facts, so it is intentionally *not* compared across machines).
    again = od.OmegaAtlasScientificDispatcher().verify_all()
    assert again.composite_sha256 == portfolio.composite_sha256
    assert len(portfolio.composite_sha256) == 64
    # The composite binds identity + verdict + metrics + detail, never timing.
    for first, second in zip(portfolio.results, again.results, strict=True):
        assert first.digest_sha256 == second.digest_sha256
        assert first.canonical_bytes() == second.canonical_bytes()
        assert first.elapsed_ns >= 0 and second.elapsed_ns >= 0
        assert first.passed and first.detail == second.detail
        assert "non-finite" not in first.detail and "Error" not in first.detail
        assert first.metrics and all(math.isfinite(v) for v in first.metrics.values())
        assert first.to_dict()["metrics"] == dict(sorted(first.metrics.items()))
        assert hashlib.sha256(first.canonical_bytes()).hexdigest() == first.digest_sha256
    h = hashlib.sha256()
    for r in portfolio.results:
        h.update(len(r.canonical_bytes()).to_bytes(8, "big"))
        h.update(r.canonical_bytes())
    assert h.hexdigest() == portfolio.composite_sha256
    d = portfolio.to_dict()
    assert d["schema"] == "creative.scientific-portfolio/1"
    assert d["total_count"] == 21 and d["passed_count"] == 21 and d["failed_kernel_ids"] == []
    assert [r["kernel_id"] for r in d["results"]] == list(od.SCIENTIFIC_KERNEL_IDS)
    assert set(d["results"][0]) == {
        "kernel_id",
        "module_path",
        "family",
        "invariant",
        "passed",
        "metrics",
        "detail",
        "digest_sha256",
        "elapsed_ns",
    }


def test_fake_clock_drives_elapsed_without_touching_the_digest() -> None:
    d = od.OmegaAtlasScientificDispatcher()
    clock = _Clock()
    report = d.verify_all(clock_ns=clock)
    assert report.elapsed_ns == 250 * 43  # 44 clock reads: start, 2 per kernel, end
    assert all(r.elapsed_ns == 250 for r in report.results)
    assert report.composite_sha256 == d.verify_all().composite_sha256
    single = d.verify(od.SCIENTIFIC_KERNEL_IDS[0], clock_ns=clock)
    assert single.elapsed_ns == 250 and single.kernel_id == od.SCIENTIFIC_KERNEL_IDS[0]


def test_canonical_bytes_are_sorted_and_precision_stable() -> None:
    a = od.canonical_verification_bytes(
        "k", "m", "atlas", "inv", True, {"b": 1.0, "a": 0.1 + 0.2}, "detail"
    )
    b = od.canonical_verification_bytes(
        "k", "m", "atlas", "inv", True, {"a": 0.1 + 0.2, "b": 1.0}, "detail"
    )
    assert a == b
    lines = a.decode("utf-8").split("\n")
    assert lines[:2] == ["kernel_id=k", "module_path=m"]
    assert lines[2] == "family=atlas"
    assert lines[3] == "invariant=inv" and lines[4] == "passed=true"
    assert lines[5].startswith("metric.a=0.30000000000000004") and lines[-1] == "detail=detail"
    failed = od.canonical_verification_bytes("k", "m", "atlas", "i", False, {}, "")
    assert failed.decode("utf-8").split("\n")[4] == "passed=false"


def test_dispatcher_fails_closed_on_a_crashing_or_dishonest_verifier() -> None:
    def boom() -> od._Measured:
        raise RuntimeError("kernel exploded")

    spec = replace(
        next(iter(od.DEFAULT_SCIENTIFIC_REGISTRY.values())),
        kernel_id="test.crashing",
        verifier=boom,
    )
    d = od.OmegaAtlasScientificDispatcher(registry={spec.kernel_id: spec})
    result = d.verify("test.crashing")
    assert not result.passed and result.metrics == {"exception": 1.0}
    assert result.detail == "RuntimeError: kernel exploded"
    assert result.kernel_id == "test.crashing" and result.module_path == spec.module_path
    report = d.verify_all()
    assert not report.all_passed and report.passed_count == 0
    assert report.failed_kernel_ids == ("test.crashing",) and report.passed_kernel_ids == ()

    dishonest = replace(spec, verifier=lambda: od._m(True, "", nan=float("nan"), inf=float("inf")))
    d2 = od.OmegaAtlasScientificDispatcher(registry={spec.kernel_id: dishonest})
    result = d2.verify("test.crashing")
    assert not result.passed and result.detail == "non-finite metric measured"
    result = d2.verify("test.crashing")
    assert not result.passed
    honest = replace(spec, verifier=lambda: od._m(False, "measured drift", err=0.5))
    d3 = od.OmegaAtlasScientificDispatcher(registry={spec.kernel_id: honest})
    result = d3.verify("test.crashing")
    assert not result.passed and result.detail == "measured drift"
    assert result.metrics == {"err": 0.5}
    # A verifier that passes but emits a non-finite metric keeps its own detail
    # *and* the non-finite annotation.
    half = replace(spec, verifier=lambda: od._m(True, "ok", x=float("nan")))
    d4 = od.OmegaAtlasScientificDispatcher(registry={spec.kernel_id: half})
    assert d4.verify("test.crashing").detail == "ok; non-finite metric measured"


def test_measured_and_spec_dataclasses_are_frozen() -> None:
    spec = next(iter(od.DEFAULT_SCIENTIFIC_REGISTRY.values()))
    measured = od._m(True, "d", a=1.0)
    assert measured.passed and measured.detail == "d" and dict(measured.metrics) == {"a": 1.0}
    assert isinstance(measured.metrics, MappingProxyType)
    assert od._finite({"a": 1.0}) and not od._finite({"a": float("inf")})
    with pytest.raises((AttributeError, TypeError)):
        spec.kernel_id = "x"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        measured.passed = False  # type: ignore[misc]
    assert isinstance(od.DEFAULT_SCIENTIFIC_REGISTRY, MappingProxyType)
    with pytest.raises(TypeError):
        od.DEFAULT_SCIENTIFIC_REGISTRY["x"] = spec  # type: ignore[index]


def test_verify_all_scientific_kernels_helper_matches_the_dispatcher() -> None:
    report = od.verify_all_scientific_kernels()
    assert report.all_passed and report.total_count == 21, _failed_kernels(report)
    fresh = od.OmegaAtlasScientificDispatcher().verify_all()
    assert report.composite_sha256 == fresh.composite_sha256
    assert isinstance(od._now_ns(), int)


def test_kernel_families_are_closed_onto_real_modules() -> None:
    """Every registered module path is importable and the family matches its root."""
    import importlib

    d = od.OmegaAtlasScientificDispatcher()
    for spec in d.registry.values():
        assert spec.module_path.startswith(f"nexus_ai_agent.creative.{spec.family}."), spec
    assert {spec.family for spec in d.registry.values()} == {
        "atlas",
        "audio_engine",
        "composition",
    }
    for spec in d.registry.values():
        assert importlib.import_module(spec.module_path).__name__ == spec.module_path
