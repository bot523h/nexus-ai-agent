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
