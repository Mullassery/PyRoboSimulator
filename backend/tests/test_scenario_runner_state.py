"""Task 2.3: worldstate-v1 emission from ScenarioRunner stepping loop."""

import pytest

from src.models.manifest import SCHEMA_VERSION, ScenarioManifest


def _manifest(extra_entities=None, goal=None) -> ScenarioManifest:
    entities = [
        {
            "name": "pothole_a",
            "entity_type": "static",
            "spawn": {"position": [12.0, 5.0, 0.1]},
            "collision": {"kind": "box", "box": [0.4, 0.4, 0.2]},
            "visual": {"kind": "color", "color_rgba": [0.1, 0.1, 0.1, 1.0]},
        },
        {
            "name": "walker_1",
            "entity_type": "human",
            "spawn": {"position": [10.0, 5.0, 0.25]},
            "collision": {"kind": "sphere", "radius": 0.2},
            "visual": {"kind": "color", "color_rgba": [0.2, 0.4, 0.8, 1.0]},
        },
    ]
    if goal is not None:
        entities[1] = dict(entities[1], goal=goal)
    if extra_entities:
        entities += extra_entities
    return ScenarioManifest.model_validate(
        {
            "schema_version": SCHEMA_VERSION,
            "scenario_id": "urban_pothole_run",
            "world_id": "world-001",
            "seed": 7,
            "timestep_s": 0.002,
            "duration_s": 2.0,
            "entities": entities,
        }
    )


@pytest.fixture
def mujoco_backend_cls():
    try:
        from src.simulators.mujoco_backend import MuJoCoBackend
    except ImportError as exc:
        pytest.skip(f"mujoco unavailable: {exc}")
    return MuJoCoBackend


def _build(m, mujoco_backend_cls):
    from src.services.scenario_runner import ScenarioRunner

    return ScenarioRunner.from_manifest(m, mujoco_backend_cls=mujoco_backend_cls)


def test_world_state_shape_and_deterministic_ids(mujoco_backend_cls):
    r = _build(_manifest(), mujoco_backend_cls)
    ws = r.build_world_state()
    assert ws["scenario_id"] == "urban_pothole_run"
    assert ws["world_id"] == "world-001"
    assert ws["clock_domain"] == "sim"
    assert ws["frame"] == "world"
    assert ws["sim_time_s"] == pytest.approx(0.0)
    assert ws["seq"] >= 0
    by_name = {e["entity_id"] for e in ws["entities"]}
    assert len(by_name) == 2
    walker = next(e for e in ws["entities"] if e["entity_type"] == "human")
    assert walker["entity_id"].startswith("ent:")
    assert walker["name"] == "walker_1"  # roboreco-v1 GT channel-name mapping
    assert walker["pose"]["frame"] == "world"
    assert walker["pose"]["quaternion_xyzw"] == [0.0, 0.0, 0.0, 1.0]
    assert walker["collision"]["radius"] == pytest.approx(0.2)
    # human is dynamic by default
    assert walker["dynamic"]["state"] is not None


def test_step_advances_sim_time_and_sequence(mujoco_backend_cls):
    r = _build(_manifest(), mujoco_backend_cls)
    first = r.build_world_state()
    r.step()
    second = r.build_world_state()
    assert second["seq"] > first["seq"]
    assert second["sim_time_s"] == pytest.approx(0.002, abs=1e-9)
    # gravity acts: dynamic human should have sunk below spawn z over a step
    human = next(
        e for e in second["entities"] if e["entity_type"] == "human"
    )
    assert human["pose"]["position"][2] < 0.25


def test_collision_event_between_entities(mujoco_backend_cls):
    overlapped = [
        {
            "name": "ball_b",
            "entity_type": "vehicle",
            "spawn": {"position": [10.0, 5.0, 0.25]},
            "collision": {"kind": "sphere", "radius": 0.25},
            "visual": {"kind": "color", "color_rgba": [1.0, 0.0, 0.0, 1.0]},
        }
    ]
    m = _manifest(extra_entities=overlapped)
    r = _build(m, mujoco_backend_cls)
    r.step()
    kinds = {(ev["kind"]) for ev in r.build_world_state()["events"]}
    collisions = [
        ev for ev in r.build_world_state()["events"] if ev["kind"] == "collision"
    ]
    assert collisions, "expected at least one collision event"
    assert all(len(ev["entity_ids"]) == 2 for ev in collisions)


def test_goal_reached_event(mujoco_backend_cls):
    m = _manifest(goal=[10.01, 5.01, 0.25])
    r = _build(m, mujoco_backend_cls)
    r.step()
    events = r.build_world_state()["events"]
    goal_evts = [e for e in events if e["kind"] == "goal_reached"]
    assert goal_evts and goal_evts[0]["entity_ids"] == [r.entity_ids["walker_1"]]
