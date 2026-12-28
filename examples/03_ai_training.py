"""Collect training data from the simulator through the Gymnasium adapter.

Rolls out a noisy "go to the goal" policy and saves the transitions, for
example for behaviour cloning or offline reinforcement learning.

Needs a checkout of the repository, pip install "pyrobosimulator[rl]", and
pip install -e . in backend/

Usage: python examples/03_ai_training.py [transitions.npz]
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import numpy as np  # noqa: E402
from pyrobosimulator import RobotGymEnv  # noqa: E402

from src.services.simulation_engine import SimulationEngine  # noqa: E402

EPISODES, MAX_STEPS = 3, 200

env = RobotGymEnv(SimulationEngine(num_agents=5, duration=60.0), agent_id=0)
rng = np.random.default_rng(0)
rows = {"observation": [], "action": [], "reward": [], "next_observation": [], "done": []}

for episode in range(EPISODES):
    observation, _ = env.reset(seed=episode)
    goal = env.engine.agents[0].goal
    total = 0.0
    for _ in range(MAX_STEPS):
        action = np.array([goal.x, goal.y]) + rng.normal(0.0, 5.0, 2)
        following, reward, terminated, truncated, _ = env.step(action)
        for key, value in zip(rows, (observation, action, reward, following, terminated)):
            rows[key].append(value)
        observation, total = following, total + reward
        if terminated or truncated:
            break
    print(f"Episode {episode}: total reward {total:.1f}")

path = sys.argv[1] if len(sys.argv) > 1 else "transitions.npz"
np.savez_compressed(path, **{key: np.array(value) for key, value in rows.items()})
print(f"Saved {len(rows['reward'])} transitions to {path}")
