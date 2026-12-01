"""The ``catalog_runtime_closure`` package is a lazy PEP 562 facade: importing it
costs nothing, modules and symbols resolve on first access, and a registry-drift
entry fails loudly instead of resolving to ``None``."""

from __future__ import annotations

import subprocess
import sys

import pytest

import nexus_ai_agent.creative.catalog_runtime_closure as pkg
from nexus_ai_agent.creative.catalog_runtime_closure import (
    omega_atlas_unified_dispatcher as od,
)
from nexus_ai_agent.creative.catalog_runtime_closure import (
    portrait_pipeline_executor as pp,
)
from nexus_ai_agent.creative.catalog_runtime_closure import (
    pwa_offline_range_conformance as pwa,
)
from nexus_ai_agent.creative.catalog_runtime_closure import (
    scene_pipeline_executor as sp,
)


def test_facade_resolves_modules_symbols_and_the_union_catalog() -> None:
    assert pkg.portrait_pipeline_executor is pp
    assert pkg.scene_pipeline_executor is sp
    assert pkg.omega_atlas_unified_dispatcher is od
    assert pkg.pwa_offline_range_conformance is pwa
    assert pkg.PORTRAIT_OPERATION_IDS is pp.PORTRAIT_OPERATION_IDS
    assert pkg.SceneInvariantError is sp.SceneInvariantError
    assert pkg.CatalogRuntimeError is pp.CatalogRuntimeError
    assert pkg.PWA_SCENARIO_IDS is pwa.PWA_SCENARIO_IDS
    assert pkg.CATALOG_OPERATION_IDS == pp.PORTRAIT_OPERATION_IDS + sp.SCENE_OPERATION_IDS
    assert len(pkg.CATALOG_OPERATION_IDS) == 20 and len(set(pkg.CATALOG_OPERATION_IDS)) == 20
    assert pkg.__getattr__("CATALOG_OPERATION_IDS") == pkg.CATALOG_OPERATION_IDS


def test_facade_advertised_names_all_resolve_and_drift_fails_loudly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in pkg.__all__:
        assert getattr(pkg, name) is not None, name
    assert set(pkg.__all__) <= set(dir(pkg))
    assert "__getattr__" in dir(pkg) and dir(pkg) == sorted(dir(pkg))
    with pytest.raises(AttributeError, match="no attribute 'not_a_catalog_symbol'"):
        pkg.not_a_catalog_symbol  # noqa: B018
    monkeypatch.setattr(pkg, "__all__", (*pkg.__all__, "RegistryDrift"))
    with pytest.raises(AttributeError, match="no attribute 'RegistryDrift'"):
        pkg.__getattr__("RegistryDrift")


def test_importing_the_facade_does_not_import_the_executors() -> None:
    code = (
        "import sys; import nexus_ai_agent.creative.catalog_runtime_closure as p; "
        "print(sorted(m for m in sys.modules if m.startswith(p.__name__)))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    loaded = eval(out.stdout.strip())  # noqa: S307 - literal list printed by our own snippet
    assert loaded == [pkg.__name__], loaded
