"""Creative Studio Workbench — exact rational timeline calculus and viewer.

This package is the Stage 5 vertical slice: rational-time NLE algebra
(:mod:`timeline_calculus`), projective viewer geometry and broadcast
colorimetric scopes (:mod:`media_viewer_geometry`), revision comparison
(:mod:`revision_comparator`), the storyboard delivery bridge and the
workbench orchestrator, plus the scientific-engine reachability bridge.

All public names are re-exported lazily (PEP 562) so importing this package
never pulls NumPy or any heavy creative module at import time.  The
dependency-free timeline calculus is importable in isolation, which keeps
minimal-dependency CI jobs (``hardening-mutations``,
``queue-ownership-mutations``) green during test collection.
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = [
    "CrossfadeLaw",
    "RationalTime",
    "RationalTimeSpan",
    "RationalTimeline",
    "TimelineClip",
    "TimelineVerificationReport",
    "TrackKind",
    "crossfade_gains",
]

_LAZY: dict[str, tuple[str, str]] = {
    "CrossfadeLaw": (
        "nexus_ai_agent.creative.studio_workbench.timeline_calculus",
        "CrossfadeLaw",
    ),
    "RationalTime": (
        "nexus_ai_agent.creative.studio_workbench.timeline_calculus",
        "RationalTime",
    ),
    "RationalTimeSpan": (
        "nexus_ai_agent.creative.studio_workbench.timeline_calculus",
        "RationalTimeSpan",
    ),
    "RationalTimeline": (
        "nexus_ai_agent.creative.studio_workbench.timeline_calculus",
        "RationalTimeline",
    ),
    "TimelineClip": (
        "nexus_ai_agent.creative.studio_workbench.timeline_calculus",
        "TimelineClip",
    ),
    "TimelineVerificationReport": (
        "nexus_ai_agent.creative.studio_workbench.timeline_calculus",
        "TimelineVerificationReport",
    ),
    "TrackKind": (
        "nexus_ai_agent.creative.studio_workbench.timeline_calculus",
        "TrackKind",
    ),
    "crossfade_gains": (
        "nexus_ai_agent.creative.studio_workbench.timeline_calculus",
        "crossfade_gains",
    ),
}


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        module_name, attr = _LAZY[name]
        module = importlib.import_module(module_name)
        return getattr(module, attr)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)
