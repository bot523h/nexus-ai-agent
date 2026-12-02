"""Unit tests for contextual strategy memory (Wave 5)."""

from __future__ import annotations

import numpy as np
import pytest

from nexus_ai_agent.memory.strategy_memory import StrategyMemory


class TestStrategyMemory:
    def test_ucb_selects_and_learns(self) -> None:
        memory = StrategyMemory(2, 3, seed=42)
        context = np.array([1.0, 0.0, 0.0])
        assert memory.select(context) in (0, 1)
        memory.update(0, context, 1.0)
        memory.update(1, context, 0.0)
        scores = memory.ucb_scores(context)
        assert len(scores) == 2
        assert scores[0] > scores[1]

    def test_ucb_prefers_the_less_explored_arm_on_tied_means(self) -> None:
        # Both arms have seen the same reward, so their means tie; the only
        # thing separating them is the exploration bonus, which shrinks with
        # observations.  A UCB that subtracts the bonus would pick the *more*
        # explored arm instead.
        memory = StrategyMemory(2, 2, seed=1)
        context = np.array([1.0, 0.0])
        for _ in range(30):
            memory.update(0, context, 0.0)
        memory.update(1, context, 0.0)
        scores = memory.ucb_scores(context)
        assert scores[1] > scores[0]
        assert memory.select(context) == 1

    def test_thompson_explores_both_arms(self) -> None:
        # With identical posteriors a sampler must vary its choice; sampling
        # the posterior mean collapses into a constant greedy argmax.
        memory = StrategyMemory(2, 2, seed=11)
        chosen = {memory.thompson_sample(np.array([1.0, 0.0])) for _ in range(40)}
        assert chosen == {0, 1}

    def test_thompson_deterministic_with_seed(self) -> None:
        first = StrategyMemory(3, 2, seed=7)
        second = StrategyMemory(3, 2, seed=7)
        context = np.array([0.5, 0.5])
        assert first.thompson_sample(context) == second.thompson_sample(context)

    def test_abstention_straddles_threshold(self) -> None:
        memory = StrategyMemory(2, 2, seed=0)
        selection = memory.select_with_abstention(np.array([1.0, 0.0]), 0.0)
        assert selection.abstain
        assert selection.lower < 0.0 < selection.upper

    def test_no_abstention_when_clear(self) -> None:
        memory = StrategyMemory(2, 2, seed=0)
        for _ in range(20):
            memory.update(0, np.array([1.0, 0.0]), 10.0)
        selection = memory.select_with_abstention(np.array([1.0, 0.0]), 0.0)
        assert not selection.abstain

    def test_validation(self) -> None:
        with pytest.raises(ValueError):
            StrategyMemory(0, 3)
        with pytest.raises(ValueError):
            StrategyMemory(True, 3)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            StrategyMemory(2, 0)
        with pytest.raises(ValueError):
            StrategyMemory(2, 3, alpha=0.0)
        with pytest.raises(ValueError):
            StrategyMemory(2, 3, alpha=True)  # type: ignore[arg-type]
        memory = StrategyMemory(2, 3)
        with pytest.raises(ValueError):
            memory.update(5, np.zeros(3), 1.0)
        with pytest.raises(ValueError):
            memory.update(True, np.zeros(3), 1.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            memory.update(0, np.zeros(2), 1.0)
        bad = np.zeros(3)
        bad[0] = float("inf")
        with pytest.raises(ValueError):
            memory.update(0, bad, 1.0)
        with pytest.raises(ValueError):
            memory.update(0, np.zeros(3), float("inf"))
        with pytest.raises(ValueError):
            memory.update(0, np.zeros(3), True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            memory.select_with_abstention(np.zeros(3), True)  # type: ignore[arg-type]

    def test_properties(self) -> None:
        memory = StrategyMemory(4, 5)
        assert memory.n_arms == 4
        assert memory.context_dim == 5
