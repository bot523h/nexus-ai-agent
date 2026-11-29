"""Reproducible N=3 microbenchmark for bounded causal-graph analysis.

Run from the repository root with PYTHONPATH=src. Wall times include Python
runtime overhead and are diagnostic, not release performance guarantees.
"""

import json
import platform
import statistics
import time
import tracemalloc

from nexus_ai_agent.memory.causal_graph import is_d_separated, minimum_backdoor_adjustment_set
from nexus_ai_agent.nagar.causal_memory import CausalGraph


def main() -> None:
    rows = []
    for _ in range(3):
        tracemalloc.start()
        parents = tuple(f"P{i}" for i in range(500))
        start = time.perf_counter()
        graph = CausalGraph((*parents, "C"), tuple((p, "C") for p in parents))
        built = time.perf_counter()
        separated = is_d_separated(graph, {"P0"}, {"P1"}, {"C"})
        queried = time.perf_counter()
        search_graph = CausalGraph(("X", "Y", *(f"N{i}" for i in range(12))), (("Y", "X"),))
        search = minimum_backdoor_adjustment_set(search_graph, "X", "Y", max_evaluations=1000)
        finished = time.perf_counter()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        rows.append(
            {
                "build_ms": (built - start) * 1000,
                "query_ms": (queried - built) * 1000,
                "search_ms": (finished - queried) * 1000,
                "peak_bytes": peak,
                "separated": separated,
                "search_status": search.status.value,
                "evaluations": search.evaluations,
                "eligible": search.eligible_candidates,
            }
        )
    summary = {}
    for key in ("build_ms", "query_ms", "search_ms", "peak_bytes"):
        values = [float(row[key]) for row in rows]
        summary[key] = {"median": statistics.median(values), "min": min(values), "max": max(values)}
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "platform": platform.platform(),
                "runs": rows,
                "summary": summary,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
