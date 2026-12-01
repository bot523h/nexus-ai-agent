"""Memory subsystem: durable long-term memory, vector fallback and bounded causal analysis.

The causal entry points are re-exported here because they are the memory
subsystem's *analysis* surface: :mod:`nexus_ai_agent.memory.causal_graph` is the
bounded (budgeted, cardinality-first) query layer over the canonical
:class:`nexus_ai_agent.nagar.causal_memory.do_calculus.CausalGraph`, which only
*validates* a candidate adjustment set. Nothing else in the tree exports the
search, so without this re-export the module is reachable from no production
root and its capability is invisible to callers.
"""

from nexus_ai_agent.memory.causal_graph import (
    BackdoorSearchResult,
    SearchStatus,
    is_d_separated,
    minimum_backdoor_adjustment_set,
)

__all__ = [
    "BackdoorSearchResult",
    "SearchStatus",
    "is_d_separated",
    "minimum_backdoor_adjustment_set",
]
