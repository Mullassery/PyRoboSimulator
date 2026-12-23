"""The packaged Gymnasium adapter over the real engine (needs both installed)."""

import numpy as np
import pytest

pytest.importorskip("gymnasium")
adapter = pytest.importorskip("pyrobosimulator.gym_env")

from src.services.simulation_engine import SimulationEngine  # noqa: E402


def _episode(env, seed):
    first, _ = env.reset(seed=seed)
    seen = [first]
    for _ in range(20):
        obs, *_ = env.step([500.0, 500.0])
        seen.append(obs)
    return np.array(seen)


def test_reset_with_a_seed_repeats_the_episode():
    env = adapter.RobotGymEnv(SimulationEngine(num_agents=5, duration=10), agent_id=0)
    first, other, again = _episode(env, 1), _episode(env, 2), _episode(env, 1)
    assert np.array_equal(first, again) and not np.array_equal(first, other)


def test_reset_without_a_seed_goes_back_to_the_start():
    env = adapter.RobotGymEnv(SimulationEngine(num_agents=5, duration=10), agent_id=0)
    start, _ = env.reset()
    env.step([0.0, 0.0])
    assert np.array_equal(env.reset()[0], start) and env.engine.current_time == 0.0
