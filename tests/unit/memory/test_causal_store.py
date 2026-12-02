"""Unit tests for the durable causal store (Wave 4)."""

from __future__ import annotations

import pytest

from nexus_ai_agent.memory.causal_graph import CausalDAG
from nexus_ai_agent.memory.causal_store import CausalStore, canonical_digest


def _graph() -> CausalDAG:
    return CausalDAG(("X", "Y"), (("X", "Y"),))


class TestCausalStore:
    def test_store_and_load_graph(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        store = CausalStore(tmp_path / "causal.db")
        try:
            digest = store.store_graph("g1", _graph())
            assert len(digest) == 64
            loaded = store.get_graph("g1")
            assert loaded.nodes == ("X", "Y")
            assert loaded.edges == (("X", "Y"),)
            assert store.list_graphs() == ("g1",)
        finally:
            store.close()

    def test_store_episode_and_intervention(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        store = CausalStore(tmp_path / "causal.db")
        try:
            store.store_graph("g1", _graph())
            episode_digest = store.store_episode("e1", "g1", {"X": 1.0, "Y": 2.0})
            intervention_digest = store.store_intervention("i1", "g1", "X", 3.0)
            assert len(episode_digest) == 64
            assert len(intervention_digest) == 64
        finally:
            store.close()

    def test_missing_graph(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        store = CausalStore(tmp_path / "causal.db")
        try:
            with pytest.raises(ValueError):
                store.get_graph("missing")
        finally:
            store.close()

    def test_validation(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        store = CausalStore(tmp_path / "causal.db")
        try:
            with pytest.raises(ValueError):
                store.store_graph("", _graph())
            with pytest.raises(TypeError):
                store.store_graph("g", "x")  # type: ignore[arg-type]
            store.store_graph("g1", _graph())
            with pytest.raises(ValueError):
                store.store_episode("", "g1", {"X": 1.0})
            with pytest.raises(ValueError):
                store.store_episode("e", "g1", {})
            with pytest.raises(ValueError):
                store.store_intervention("", "g1", "X", 1.0)
            with pytest.raises(ValueError):
                store.store_intervention("i", "g1", "", 1.0)
            with pytest.raises(TypeError):
                store.store_intervention("i", "g1", "X", True)  # type: ignore[arg-type]
        finally:
            store.close()

    def test_context_manager(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        with CausalStore(tmp_path / "causal.db") as store:
            store.store_graph("g1", _graph())
            assert store.list_graphs() == ("g1",)

    def test_canonical_digest_stable(self) -> None:
        assert canonical_digest({"a": 1}) == canonical_digest({"a": 1})
        assert canonical_digest({"a": 1}) != canonical_digest({"a": 2})
