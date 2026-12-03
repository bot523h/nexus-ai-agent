"""Catalog runtime closure: the 20 catalog portrait/scene operations on real tensors.

Every operation in the studio catalog that previously had no runtime kernel
behind it is executed here by the real ``creative.composition`` and
``creative.morpheus`` kernels on ``numpy`` arrays, verified against a physical
invariant, PNG-encoded and bound to an ``ArtifactPassport``.

The package is a lazy facade (PEP 562): importing it costs nothing, the
executors are imported on first attribute access so FastAPI routers can expose
them without paying for ``numpy``/``Pillow`` at import time.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ._real_bytes import (
        PNG_SIGNATURE,
        PngError,
        Region,
        decode_png,
        dilate_mask,
        ellipse_mask,
        encode_png,
        freeze_array,
        high_frequency_energy,
        identity_correlation,
        illumination_invariant_identity,
        luminance,
        pearson,
        rect_mask,
        relative_luminance_mean,
        skin_absorbance,
        to_float01,
        to_uint8,
        uint8_png_sha256,
    )
    from .omega_atlas_unified_dispatcher import (
        DEFAULT_SCIENTIFIC_REGISTRY,
        SCIENTIFIC_KERNEL_IDS,
        KernelFamily,
        KernelVerification,
        OmegaAtlasScientificDispatcher,
        ScientificDispatcherError,
        ScientificKernelSpec,
        ScientificPortfolioReport,
        canonical_verification_bytes,
        verify_all_scientific_kernels,
    )
    from .portrait_pipeline_executor import (
        PORTRAIT_OPERATION_IDS,
        CatalogRuntimeError,
        PortraitFrame,
        PortraitInvariantError,
        PortraitOperationResult,
        PortraitPipelineError,
        PortraitPipelineReport,
        bind_artifact_passport,
        execute_portrait_operation,
        run_portrait_pipeline,
        synthetic_portrait_subject,
        write_result_png,
    )
    from .pwa_offline_range_conformance import (
        PWA_SCENARIO_IDS,
        CasBlobUsage,
        DropInjectingRangeStreamer,
        FaultInjectingRangeStreamer,
        OfflineServiceWorkerEmulator,
        PinnedEvictionPlan,
        PwaConformanceError,
        PwaConformanceReport,
        PwaConnectionDrop,
        PwaQuotaExceededError,
        PwaScenarioId,
        PwaScenarioResult,
        PwaShellFingerprint,
        RangeRequestRecord,
        ServiceWorkerShellContract,
        ShellCacheEntry,
        parse_service_worker_shell,
        plan_pinned_lru_eviction,
        run_pwa_conformance,
    )
    from .scene_pipeline_executor import (
        SCENE_OPERATION_IDS,
        SceneFrame,
        SceneInvariantError,
        SceneOperationResult,
        ScenePipelineError,
        ScenePipelineReport,
        execute_scene_operation,
        run_scene_pipeline,
        synthetic_scene_subject,
        write_scene_result_png,
    )

_MODULES: Final[tuple[str, ...]] = (
    "_real_bytes",
    "portrait_pipeline_executor",
    "scene_pipeline_executor",
    "omega_atlas_unified_dispatcher",
    "pwa_offline_range_conformance",
)

__all__: Final[tuple[str, ...]] = (
    "CATALOG_OPERATION_IDS",
    "DEFAULT_SCIENTIFIC_REGISTRY",
    "KernelFamily",
    "KernelVerification",
    "OmegaAtlasScientificDispatcher",
    "PNG_SIGNATURE",
    "SCIENTIFIC_KERNEL_IDS",
    "ScientificDispatcherError",
    "ScientificKernelSpec",
    "ScientificPortfolioReport",
    "PWA_SCENARIO_IDS",
    "PngError",
    "PinnedEvictionPlan",
    "PwaConformanceError",
    "PwaConformanceReport",
    "PwaConnectionDrop",
    "PwaQuotaExceededError",
    "PwaScenarioId",
    "PwaScenarioResult",
    "PwaShellFingerprint",
    "RangeRequestRecord",
    "Region",
    "CasBlobUsage",
    "DropInjectingRangeStreamer",
    "FaultInjectingRangeStreamer",
    "OfflineServiceWorkerEmulator",
    "SceneFrame",
    "SceneInvariantError",
    "SceneOperationResult",
    "ScenePipelineError",
    "ScenePipelineReport",
    "SCENE_OPERATION_IDS",
    "ServiceWorkerShellContract",
    "ShellCacheEntry",
    "PortraitFrame",
    "CatalogRuntimeError",
    "PortraitInvariantError",
    "PortraitOperationResult",
    "PortraitPipelineError",
    "PortraitPipelineReport",
    "PORTRAIT_OPERATION_IDS",
    "bind_artifact_passport",
    "canonical_verification_bytes",
    "catalog_registry",
    "decode_png",
    "dilate_mask",
    "ellipse_mask",
    "encode_png",
    "execute_portrait_operation",
    "execute_scene_operation",
    "freeze_array",
    "high_frequency_energy",
    "identity_correlation",
    "illumination_invariant_identity",
    "luminance",
    "parse_service_worker_shell",
    "pearson",
    "plan_pinned_lru_eviction",
    "rect_mask",
    "relative_luminance_mean",
    "run_portrait_pipeline",
    "run_pwa_conformance",
    "run_scene_pipeline",
    "skin_absorbance",
    "synthetic_portrait_subject",
    "synthetic_scene_subject",
    "to_float01",
    "to_uint8",
    "uint8_png_sha256",
    "verify_all_scientific_kernels",
    "write_result_png",
    "write_scene_result_png",
)


def __getattr__(name: str) -> object:
    """Lazily import the executor module that owns ``name``."""
    if name == "CATALOG_OPERATION_IDS":
        from .portrait_pipeline_executor import PORTRAIT_OPERATION_IDS
        from .scene_pipeline_executor import SCENE_OPERATION_IDS

        return PORTRAIT_OPERATION_IDS + SCENE_OPERATION_IDS
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    for module_name in _MODULES:
        module = importlib.import_module(f"{__name__}.{module_name}")
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
