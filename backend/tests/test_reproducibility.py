"""Same seed, same result, whatever else draws from numpy's global state."""

import random

import numpy as np
import pytest

from src.sensors.noise_models import (
    GaussianNoiseGenerator,
    LidarSimulator,
    PoissonNoiseGenerator,
    ThermalEmissivityModel,
)
from src.services.scenario_generation import AdvancedScenarioGenerator
from src.services.scenario_generator import ScenarioBuilder, SpawnZone
from src.services.sensors import SensorManager
from src.services.simulation_engine import SimulationEngine


def _world(engine):
    return [(a.position.x, a.position.y, a.goal.x, a.goal.y) for a in engine.agents.values()]


def _frames(engine):
    agent = engine.agents[0]
    return agent.generate_depth_map(), agent.generate_rgb_frame(), agent.generate_thermal_image()


def test_seed_decides_the_world():
    make = lambda seed: SimulationEngine(num_agents=20, duration=5, seed=seed)  # noqa: E731
    assert _world(make(1)) == _world(make(1)) != _world(make(2))


def test_the_default_world_has_not_changed():
    agent = SimulationEngine(num_agents=3, duration=5).agents[0]
    expected = np.random.RandomState(42).uniform(0, 1000)
    assert agent.position.x == pytest.approx(expected)


def test_a_run_and_its_sensors_repeat_despite_global_draws():
    def run():
        engine = SimulationEngine(num_agents=30, duration=5, seed=5)
        for _ in range(50):
            np.random.random(3)
            engine.step()
        return _world(engine), _frames(engine)

    np.random.seed(1)
    first = run()
    np.random.seed(2)
    assert run() == first


def test_the_engine_leaves_the_callers_random_state_alone():
    np.random.seed(3)
    expected = np.random.random()
    np.random.seed(3)
    SimulationEngine(num_agents=5, duration=5)
    assert np.random.random() == expected


def test_reset_starts_over_and_can_change_the_seed():
    engine = SimulationEngine(num_agents=20, duration=5, seed=1)
    start, frames = _world(engine), _frames(engine)
    for _ in range(40):
        engine.step()
    engine.reset()
    assert (_world(engine), _frames(engine)) == (start, frames)
    assert (engine.current_time, engine.total_collisions, engine.goals_reached) == (0.0, 0, 0)
    engine.reset(seed=2)
    assert _world(engine) == _world(SimulationEngine(num_agents=20, duration=5, seed=2)) != start


def test_agents_do_not_share_noise():
    engine = SimulationEngine(num_agents=2, duration=5)
    a, b = (engine.agents[i]._noise.normal(size=8) for i in (0, 1))
    assert not np.array_equal(a, b)


def test_negative_seed_is_refused():
    with pytest.raises(ValueError):
        SimulationEngine(num_agents=1, duration=1, seed=-1)
    with pytest.raises(ValueError):
        SimulationEngine(num_agents=1, duration=1).reset(seed=-1)


def test_noise_models_take_a_generator():
    def draw(seed):
        rng = np.random.default_rng(seed)
        data = np.full((8, 8), 50.0)
        lidar = LidarSimulator(rng=rng)
        return np.concatenate(
            [
                GaussianNoiseGenerator(rng=rng).apply(data),
                PoissonNoiseGenerator(rng=rng).apply(data),
                lidar.apply_multipath_error(data),
                lidar.apply_rain_effect(data, 0.5),
                ThermalEmissivityModel(rng=rng).add_noise(data),
            ]
        )

    assert np.array_equal(draw(1), draw(1), equal_nan=True)
    assert not np.array_equal(draw(1), draw(2), equal_nan=True)


def test_scenarios_repeat():
    world = lambda seed: ScenarioBuilder.random_world(10, seed=seed).to_dict()  # noqa
    assert world(4) == world(4) != world(5)
    zone = SpawnZone(0, 0, 10, 5)
    assert zone.sample_position(np.random.default_rng(1)) == zone.sample_position(
        np.random.default_rng(1)
    )

    def advanced(seed):
        random.seed()
        made = AdvancedScenarioGenerator(seed=seed).generate_scenario_batch(10)
        return [(s.difficulty, s.environment, s.region, s.weather, s.human_density) for s in made]

    assert advanced(1) == advanced(1) != advanced(2)


def test_placeholder_sensors_work_and_repeat():
    def read():
        manager = SensorManager(agent_id=1)
        for add in ("rgb", "depth", "lidar", "thermal"):
            getattr(manager, f"add_{add}_sensor")()
        return manager.get_all_sensor_readings()

    first, second = read(), read()
    assert first["depth"].dtype == np.float32 and first["thermal"].dtype == np.float32
    assert np.array_equal(first["depth"], second["depth"])
    assert np.array_equal(first["thermal"], second["thermal"])
    assert first["lidar"] == second["lidar"]
