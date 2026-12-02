"""Scientific-engine reachability bridge (Wave 3).

A clean, deterministic facade connecting the previously unreachable
scientific modules into the Studio Workbench inspection/diagnostic
pipeline:

* ``creative/composition/portrait_ops.py`` and ``scene_ops.py``
* ``creative/audio_engine/cinema_kernels.py`` and ``ambisonics_binaural_fdn.py``
* ``creative/atlas/studio_render_adapter.py``

Every probe imports its engine lazily inside the method body, so importing
this module never pulls a heavy creative dependency.  A probe that cannot
be imported reports ``available=False`` with the failure reason instead of
raising — diagnostics must fail closed, never crash the workbench.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

__all__ = [
    "EngineProbe",
    "ScientificEngineBridge",
    "ScientificEngineReport",
    "reachable_modules",
]

#: The five scientific modules this bridge makes reachable (STATIC AST).
REACHABLE_MODULES: tuple[str, ...] = (
    "nexus_ai_agent.creative.composition.portrait_ops",
    "nexus_ai_agent.creative.composition.scene_ops",
    "nexus_ai_agent.creative.audio_engine.cinema_kernels",
    "nexus_ai_agent.creative.audio_engine.ambisonics_binaural_fdn",
    "nexus_ai_agent.creative.atlas.studio_render_adapter",
)


def reachable_modules() -> tuple[str, ...]:
    """Return the scientific module paths reachable from the workbench."""
    return REACHABLE_MODULES


@dataclass(frozen=True)
class EngineProbe:
    """One engine's reachability probe."""

    module: str
    available: bool
    detail: str
    #: Digest of the *computed* result of a diagnostic pass, when one ran.  An
    #: import check proves a module is loadable; a digest proves it answered.
    measurement_sha256: str = ""


@dataclass(frozen=True)
class ScientificEngineReport:
    """Aggregate diagnostic over all five scientific engines."""

    probes: tuple[EngineProbe, ...]
    all_available: bool


class ScientificEngineBridge:
    """Lazy-import facade over the five scientific engines."""

    def check_portrait_ops(self) -> EngineProbe:
        try:
            import nexus_ai_agent.creative.composition.portrait_ops as portrait_ops

            return EngineProbe(
                module="nexus_ai_agent.creative.composition.portrait_ops",
                available=True,
                detail=f"handlers={len(getattr(portrait_ops, 'PORTRAIT_HANDLERS', {}))}",
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics fail closed
            return EngineProbe(
                module="nexus_ai_agent.creative.composition.portrait_ops",
                available=False,
                detail=f"unavailable: {type(exc).__name__}",
            )

    def check_scene_ops(self) -> EngineProbe:
        try:
            import nexus_ai_agent.creative.composition.scene_ops as scene_ops

            return EngineProbe(
                module="nexus_ai_agent.creative.composition.scene_ops",
                available=True,
                detail=f"handlers={len(getattr(scene_ops, 'SCENE_HANDLERS', {}))}",
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics fail closed
            return EngineProbe(
                module="nexus_ai_agent.creative.composition.scene_ops",
                available=False,
                detail=f"unavailable: {type(exc).__name__}",
            )

    def check_cinema_kernels(self) -> EngineProbe:
        try:
            import nexus_ai_agent.creative.audio_engine.cinema_kernels as cinema_kernels

            return EngineProbe(
                module="nexus_ai_agent.creative.audio_engine.cinema_kernels",
                available=True,
                detail=f"exports={len(getattr(cinema_kernels, '__all__', []))}",
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics fail closed
            return EngineProbe(
                module="nexus_ai_agent.creative.audio_engine.cinema_kernels",
                available=False,
                detail=f"unavailable: {type(exc).__name__}",
            )

    def check_ambisonics(self) -> EngineProbe:
        try:
            import nexus_ai_agent.creative.audio_engine.ambisonics_binaural_fdn as ambisonics

            return EngineProbe(
                module="nexus_ai_agent.creative.audio_engine.ambisonics_binaural_fdn",
                available=True,
                detail=f"exports={len(getattr(ambisonics, '__all__', []))}",
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics fail closed
            return EngineProbe(
                module="nexus_ai_agent.creative.audio_engine.ambisonics_binaural_fdn",
                available=False,
                detail=f"unavailable: {type(exc).__name__}",
            )

    def check_atlas_adapter(self) -> EngineProbe:
        try:
            import nexus_ai_agent.creative.atlas.studio_render_adapter as studio_render_adapter

            return EngineProbe(
                module="nexus_ai_agent.creative.atlas.studio_render_adapter",
                available=True,
                detail=(
                    "operation="
                    f"{getattr(studio_render_adapter, 'STUDIO_RENDER_OPERATION', 'unknown')}"
                ),
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics fail closed
            return EngineProbe(
                module="nexus_ai_agent.creative.atlas.studio_render_adapter",
                available=False,
                detail=f"unavailable: {type(exc).__name__}",
            )

    def diagnose(self) -> ScientificEngineReport:
        """Probe all five engines and aggregate the diagnostic."""
        probes = (
            self.check_portrait_ops(),
            self.check_scene_ops(),
            self.check_cinema_kernels(),
            self.check_ambisonics(),
            self.check_atlas_adapter(),
        )
        return ScientificEngineReport(
            probes=probes,
            all_available=all(probe.available for probe in probes),
        )

    # -- executable diagnostics ------------------------------------------

    @staticmethod
    def _measured(module: str, compute: Callable[[], tuple[str, str]]) -> EngineProbe:
        """Run one deterministic computation and digest its result."""
        try:
            detail, payload = compute()
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        except Exception as exc:  # noqa: BLE001 - diagnostics fail closed
            return EngineProbe(
                module=module,
                available=False,
                detail=f"unavailable: {type(exc).__name__}: {exc}",
            )
        return EngineProbe(module=module, available=True, detail=detail, measurement_sha256=digest)

    def probe_portrait_computation(self) -> EngineProbe:
        """Hash the real portrait handler table (not just the module object)."""

        def compute() -> tuple[str, str]:
            import nexus_ai_agent.creative.composition.portrait_ops as portrait_ops

            table = getattr(portrait_ops, "PORTRAIT_HANDLERS", None)
            if not isinstance(table, dict) or not table:
                raise RuntimeError("portrait handler table is empty")
            names = sorted(str(name) for name in table)
            return (
                f"handlers={len(names)} first={names[0]}",
                "|".join(names),
            )

        return self._measured(REACHABLE_MODULES[0], compute)

    def probe_scene_computation(self) -> EngineProbe:
        """Hash the real scene handler table."""

        def compute() -> tuple[str, str]:
            import nexus_ai_agent.creative.composition.scene_ops as scene_ops

            table = getattr(scene_ops, "SCENE_HANDLERS", None)
            if not isinstance(table, dict) or not table:
                raise RuntimeError("scene handler table is empty")
            names = sorted(str(name) for name in table)
            return (f"handlers={len(names)} first={names[0]}", "|".join(names))

        return self._measured(REACHABLE_MODULES[1], compute)

    def probe_cinema_computation(self) -> EngineProbe:
        """Evaluate the Zwicker Bark mapping and check it is monotone."""

        def compute() -> tuple[str, str]:
            import nexus_ai_agent.creative.audio_engine.cinema_kernels as kernels

            bands = [float(kernels.zwicker_bark_hz(hz)) for hz in (100.0, 1_000.0, 10_000.0)]
            if not bands[0] < bands[1] < bands[2]:
                raise RuntimeError(f"Bark mapping is not monotone: {bands}")
            return (
                f"bark@1k={bands[1]:.6f} bark@10k={bands[2]:.6f}",
                "|".join(f"{value:.12f}" for value in bands),
            )

        return self._measured(REACHABLE_MODULES[2], compute)

    def probe_ambisonics_computation(self) -> EngineProbe:
        """Encode a frontal source and check the SN3D normalisation."""

        def compute() -> tuple[str, str]:
            import numpy as np

            import nexus_ai_agent.creative.audio_engine.ambisonics_binaural_fdn as ambisonics

            harmonics = np.asarray(
                ambisonics.sn3d_harmonics(
                    1,
                    np.array([0.0]),
                    np.array([0.0]),
                )
            )
            if harmonics.shape[0] != 4:
                raise RuntimeError(
                    f"first-order ambisonics must have 4 channels, got {harmonics.shape}"
                )
            frontal = float(harmonics[0, 0])
            if abs(frontal - 1.0) > 1e-9:
                raise RuntimeError(f"SN3D W channel at the front must be 1, got {frontal}")
            return (
                f"channels={harmonics.shape[0]} w={frontal:.6f}",
                ",".join(f"{float(value):.12f}" for value in harmonics[:, 0]),
            )

        return self._measured(REACHABLE_MODULES[3], compute)

    def probe_atlas_computation(self) -> EngineProbe:
        """Bind the ATLAS operation name and digest its declared permission."""

        def compute() -> tuple[str, str]:
            import nexus_ai_agent.creative.atlas.studio_render_adapter as adapter

            operation = getattr(adapter, "STUDIO_RENDER_OPERATION", None)
            if not isinstance(operation, str) or not operation:
                raise RuntimeError("ATLAS adapter declares no operation")
            authorizer = getattr(adapter, "studio_authorizer", None)
            if not callable(authorizer):
                raise RuntimeError("ATLAS adapter exposes no authorizer")
            return (f"operation={operation}", f"{operation}:{authorizer.__name__}")

        return self._measured(REACHABLE_MODULES[4], compute)

    def execute_diagnostic_probe(self) -> ScientificEngineReport:
        """Run one deterministic computation per engine, fail-closed.

        Unlike :meth:`diagnose` (which proves importability), this proves each
        engine *answers*: the handler tables hash, the Bark mapping is monotone,
        the SN3D W channel is 1 at the front, and the ATLAS adapter binds both
        its operation and its authorizer.  Every probe records the digest of the
        value it computed, so two runs that disagree differ visibly.
        """
        probes = (
            self.probe_portrait_computation(),
            self.probe_scene_computation(),
            self.probe_cinema_computation(),
            self.probe_ambisonics_computation(),
            self.probe_atlas_computation(),
        )
        return ScientificEngineReport(
            probes=probes,
            all_available=all(probe.available for probe in probes),
        )
