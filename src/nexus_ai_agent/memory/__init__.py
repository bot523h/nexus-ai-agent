"""Stage 5 memory: causal store, counterfactual engine, strategy memory.

All Stage 5 classes are re-exported lazily (PEP 562) so importing this
package never pulls NumPy at import time.  The leaf-layer rule still holds:
``memory/`` imports only the standard library and NumPy — never
``features/`` or ``bot/``.
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = [
    "CalibrationReport",
    "CausalDAG",
    "CausalStore",
    "CounterfactualEngine",
    "CounterfactualResult",
    "CounterfactualVerdict",
    "EProcess",
    "EmpiricalBernsteinCS",
    "LineageNode",
    "LineageReconciliationReport",
    "LineageReconciler",
    "LinearGaussianSCM",
    "StrategyMemory",
    "StrategySelection",
    "brier_score",
    "compute_node_digest",
    "counterfactual_coverage",
    "expected_calibration_error",
    "strategy_regret",
]

_LAZY: dict[str, tuple[str, str]] = {
    "CalibrationReport": ("nexus_ai_agent.memory.evaluation_harness", "CalibrationReport"),
    "CausalDAG": ("nexus_ai_agent.memory.causal_graph", "CausalDAG"),
    "CausalStore": ("nexus_ai_agent.memory.causal_store", "CausalStore"),
    "CounterfactualEngine": ("nexus_ai_agent.memory.counterfactual_engine", "CounterfactualEngine"),
    "CounterfactualResult": ("nexus_ai_agent.memory.counterfactual_engine", "CounterfactualResult"),
    "CounterfactualVerdict": (
        "nexus_ai_agent.memory.counterfactual_engine",
        "CounterfactualVerdict",
    ),
    "EProcess": ("nexus_ai_agent.memory.sequential_inference", "EProcess"),
    "EmpiricalBernsteinCS": ("nexus_ai_agent.memory.sequential_inference", "EmpiricalBernsteinCS"),
    "LineageNode": ("nexus_ai_agent.memory.lineage_reconciler", "LineageNode"),
    "LineageReconciliationReport": (
        "nexus_ai_agent.memory.lineage_reconciler",
        "LineageReconciliationReport",
    ),
    "LineageReconciler": ("nexus_ai_agent.memory.lineage_reconciler", "LineageReconciler"),
    "LinearGaussianSCM": ("nexus_ai_agent.memory.counterfactual_engine", "LinearGaussianSCM"),
    "StrategyMemory": ("nexus_ai_agent.memory.strategy_memory", "StrategyMemory"),
    "StrategySelection": ("nexus_ai_agent.memory.strategy_memory", "StrategySelection"),
    "brier_score": ("nexus_ai_agent.memory.evaluation_harness", "brier_score"),
    "compute_node_digest": ("nexus_ai_agent.memory.lineage_reconciler", "compute_node_digest"),
    "counterfactual_coverage": (
        "nexus_ai_agent.memory.evaluation_harness",
        "counterfactual_coverage",
    ),
    "expected_calibration_error": (
        "nexus_ai_agent.memory.evaluation_harness",
        "expected_calibration_error",
    ),
    "strategy_regret": ("nexus_ai_agent.memory.evaluation_harness", "strategy_regret"),
}


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        module_name, attr = _LAZY[name]
        module = importlib.import_module(module_name)
        return getattr(module, attr)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)
