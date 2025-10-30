from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.ai.rl_agents.finrl_adapter import (
    FinRLTradingEnv,
    JSONPolicyPersistence,
)


@pytest.mark.parametrize(
    "actions",
    (
        [1, 0, 2],
        [0, 0, 0],
    ),
)
def test_environment_generates_rewards(actions: list[int]) -> None:
    env = FinRLTradingEnv(
        predictions=[0.2, -0.1, 0.05],
        risk_metrics={"drawdown": 0.1, "volatility": 0.2},
        confidence=0.8,
    )
    state = env.reset()
    assert pytest.approx(state[0]) == 0.2
    total_reward = 0.0
    done = False
    step_index = 0
    while not done:
        state, reward, done, info = env.step(actions[min(step_index, len(actions) - 1)])
        total_reward += reward
        step_index += 1
        assert "risk_penalty" in info
        assert isinstance(reward, float)
    assert env.episodes
    last_episode = env.episodes[-1]
    assert pytest.approx(last_episode.total_reward) == pytest.approx(total_reward)


def test_policy_persistence_roundtrip(tmp_path: Path) -> None:
    store = JSONPolicyPersistence(tmp_path)
    payload = {"agent": "test", "avg_reward": 1.23}
    path = store.save_policy("job-1", payload)
    assert path.exists()
    loaded = store.load_policy("job-1")
    assert loaded == json.loads(json.dumps(payload))
