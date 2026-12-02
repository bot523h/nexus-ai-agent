"""Stage 5 memory defensive-path tests (Wave 6 coverage closure).

Covers the fail-closed branches: canonical-JSON fallbacks, SQLite rollback
paths, in-memory store lifetimes, PSD guards, Cholesky degradation, and
probe failures — each asserted as a behaviour, not a line touch.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from nexus_ai_agent.memory import causal_store as store_mod
from nexus_ai_agent.memory.causal_graph import CausalDAG
from nexus_ai_agent.memory.causal_store import CausalStore, canonical_digest
from nexus_ai_agent.memory.counterfactual_engine import (
    CounterfactualEngine,
    CounterfactualVerdict,
    LinearGaussianSCM,
)
from nexus_ai_agent.memory.strategy_memory import StrategyMemory


class TestCanonicalDigestSpelling:
    def test_digest_is_the_sorted_key_json_spelling(self) -> None:
        assert canonical_digest({"b": 2, "a": 1}) == hashlib.sha256(b'{"a":1,"b":2}').hexdigest()

    def test_digest_keeps_non_ascii_readable(self) -> None:
        # ensure_ascii=False is part of the repository's canonical spelling; an
        # escaped form would hash differently for the same logical record.
        assert (
            canonical_digest({"fa": "برش"}) == hashlib.sha256('{"fa":"برش"}'.encode()).hexdigest()
        )

    def test_store_writes_use_the_same_spelling(self) -> None:
        store = CausalStore(":memory:")
        try:
            digest = store.store_graph("g1", CausalDAG(("X", "Y"), (("X", "Y"),)))
            assert digest == canonical_digest({"nodes": ["X", "Y"], "edges": [["X", "Y"]]})
        finally:
            store.close()


class TestStoreLifecycle:
    def test_in_memory_store_round_trip(self) -> None:
        store = CausalStore(":memory:")
        with store as entered:
            assert entered is store
            entered.store_graph("g1", CausalDAG(("X",), ()))
            assert entered.list_graphs() == ("g1",)
        # close() is idempotent: a second close must be a no-op, not an error.
        store.close()
        assert store._conn is None

    def test_duplicate_graph_rolls_back_and_raises(self, tmp_path: Path) -> None:
        store = CausalStore(tmp_path / "dup.db")
        try:
            store.store_graph("g1", CausalDAG(("X",), ()))
            with pytest.raises(sqlite3.IntegrityError):
                store.store_graph("g1", CausalDAG(("X",), ()))
            # The rollback left the first row intact and the connection usable.
            assert store.list_graphs() == ("g1",)
        finally:
            store.close()

    def test_episode_for_unknown_graph_violates_foreign_key(self, tmp_path: Path) -> None:
        store = CausalStore(tmp_path / "fk.db")
        try:
            with pytest.raises(sqlite3.IntegrityError):
                store.store_episode("e1", "missing-graph", {"X": 1.0})
            assert store.list_graphs() == ()
        finally:
            store.close()

    def test_intervention_for_unknown_graph_violates_foreign_key(self, tmp_path: Path) -> None:
        store = CausalStore(tmp_path / "fk2.db")
        try:
            with pytest.raises(sqlite3.IntegrityError):
                store.store_intervention("i1", "missing-graph", "X", 1.0)
        finally:
            store.close()

    def test_cycle_rejection_guards_against_a_non_validating_graph(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Defense in depth: even a graph object that bypassed construction-time
        # validation (here: a stubbed topological order) cannot be persisted
        # once Kahn's algorithm reports fewer nodes than the graph holds.
        graph = CausalDAG(("A", "B"), (("A", "B"),))
        monkeypatch.setattr(CausalDAG, "topological_order", lambda self: ("A",))
        store = CausalStore(tmp_path / "cycle.db")
        try:
            with pytest.raises(ValueError, match="acyclic"):
                store.store_graph("g", graph)
            assert store.list_graphs() == ()
        finally:
            store.close()


class TestCausalGraphDefensive:
    def test_diamond_descendants_are_deduplicated(self) -> None:
        dag = CausalDAG(
            ("X", "M1", "M2", "Y"), (("X", "M1"), ("X", "M2"), ("M1", "Y"), ("M2", "Y"))
        )
        assert dag.descendants("X") == frozenset({"M1", "M2", "Y"})

    def test_conditioning_on_an_endpoint_separates_it(self) -> None:
        dag = CausalDAG(("X", "Y"), (("X", "Y"),))
        # Conditioning on ``X`` removes it from the moral graph, so the pair is
        # reported separated rather than silently connected.
        assert dag.is_d_separated("X", "Y", {"X"}) is True

    def test_unknown_node_is_rejected(self) -> None:
        dag = CausalDAG(("X", "Y"), (("X", "Y"),))
        with pytest.raises(ValueError):
            dag.is_d_separated("X", "Z", set())


class TestCounterfactualWithoutEvidence:
    def test_pure_prior_abduction_is_the_prior(self) -> None:
        scm = LinearGaussianSCM(
            nodes=("X", "Y"),
            coefficients={"X": {}, "Y": {"X": 2.0}},
            noise_variances={"X": 1.0, "Y": 1.0},
            topological_order=("X", "Y"),
        )
        dag = CausalDAG(("X", "Y"), (("X", "Y"),))
        engine = CounterfactualEngine(scm, dag)
        result = engine.infer_counterfactual({}, {"X": 3.0}, "Y", 100)
        assert result.verdict is CounterfactualVerdict.ESTIMATED
        # No evidence means no abduction: mu_Y = 2 * 3 = 6 with the prior noise.
        # The surgery also removes eps_X, so only Var(eps_Y) remains -- inflated
        # by 1 + 1/n because the posterior is estimated from n = 100 samples.
        assert result.mu_y == pytest.approx(6.0)
        assert result.sigma2_y == pytest.approx(1.0 * (1.0 + 1.0 / 100))


class TestStrategyMemoryGuards:
    def test_psd_verification_rejects_an_indefinite_matrix(self) -> None:
        indefinite = np.array([[1.0, 0.0], [0.0, -1.0]])
        with pytest.raises(ValueError, match="PSD"):
            StrategyMemory._verify_psd(indefinite)

    def test_cholesky_failure_degrades_to_the_mean_sample(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        memory = StrategyMemory(n_arms=2, context_dim=2, seed=7)

        def explode(_matrix: np.ndarray) -> np.ndarray:
            raise np.linalg.LinAlgError("synthetic")

        monkeypatch.setattr(np.linalg, "cholesky", explode)
        arm = memory.thompson_sample(np.array([1.0, 0.0]))
        # Degraded sampling still returns a legal arm instead of raising.
        assert arm in (0, 1)


class TestLazyExports:
    def test_unknown_attribute_raises(self) -> None:
        import nexus_ai_agent.creative.studio_workbench as workbench_pkg
        import nexus_ai_agent.memory as memory_pkg

        with pytest.raises(AttributeError):
            _ = memory_pkg.not_a_stage5_symbol
        with pytest.raises(AttributeError):
            _ = workbench_pkg.not_a_workbench_symbol

    def test_dir_lists_the_public_surface(self) -> None:
        import nexus_ai_agent.creative.studio_workbench as workbench_pkg
        import nexus_ai_agent.memory as memory_pkg

        assert "CausalDAG" in dir(memory_pkg)
        assert dir(workbench_pkg) == sorted(workbench_pkg.__all__)

    def test_lazy_attribute_resolves(self) -> None:
        import nexus_ai_agent.memory as memory_pkg

        assert memory_pkg.CausalDAG is CausalDAG


def test_store_module_exports_are_stable() -> None:
    assert store_mod.__all__ == ["CausalStore", "canonical_digest"]
