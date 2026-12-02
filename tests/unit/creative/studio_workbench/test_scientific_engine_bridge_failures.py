"""Scientific-engine bridge failure-path tests (Wave 3/6).

The bridge exists to prove reachability, so its honest failure mode matters
as much as its success: an engine that cannot be imported must be reported
as ``available=False`` with a typed reason, never raised.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator

import pytest

from nexus_ai_agent.creative.studio_workbench.scientific_engine_bridge import (
    REACHABLE_MODULES,
    ScientificEngineBridge,
    reachable_modules,
)

PROBES = (
    "check_portrait_ops",
    "check_scene_ops",
    "check_cinema_kernels",
    "check_ambisonics",
    "check_atlas_adapter",
)


@pytest.fixture()
def broken_imports(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Make every engine module unimportable (``None`` in ``sys.modules``)."""

    for module in REACHABLE_MODULES:
        monkeypatch.setitem(sys.modules, module, None)
        for parent in (
            "nexus_ai_agent.creative.composition",
            "nexus_ai_agent.creative.audio_engine",
        ):
            monkeypatch.delitem(sys.modules, parent, raising=False)
    yield


class TestBridgeFailurePaths:
    @pytest.mark.parametrize("probe", PROBES)
    def test_each_probe_fails_closed(self, broken_imports: None, probe: str) -> None:
        result = getattr(ScientificEngineBridge(), probe)()
        assert result.available is False
        assert result.detail.startswith("unavailable: ")
        assert result.module in reachable_modules()

    def test_diagnose_reports_no_availability_when_all_engines_are_broken(
        self, broken_imports: None
    ) -> None:
        report = ScientificEngineBridge().diagnose()
        assert report.all_available is False
        assert all(not configured.available for configured in report.probes)
        assert len(report.probes) == len(REACHABLE_MODULES)
