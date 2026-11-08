"""Task 2.6: runtime mutation — add_entity/remove_entity with env-change events."""


import pytest

from src.models.manifest import (
    SCHEMA_VERSION,
    EntitySpec,
    ScenarioManifest,
)
from src.services.scenario_runner import ScenarioRunner
from src.simulators.mujoco_backend import MuJoCoBackend


def _base_manifest():
    return ScenarioManifest.model_validate(
        {
            "schema_version": SCHEMA_VERSION,
            "scenario_id": "mutation",
            "world_id": "flat-floor",
            "seed": 11,
            "timestep_s": 0.002,
            "duration_s": 2.0,
            "entities": [
                {
                    "name": "robot_1",
                    "entity_type": "robot",
                    "spawn": {"position": [10.0, 5.0, 0.3]},
                    "collision": {"kind": "sphere", "radius": 0.2},
                    "visual": {"kind": "color", "color_rgba": [0.2, 0.4, 0.8, 1.0]},
                }
            ],
        }
    )


@pytest.fixture
def runner():
    manifest = _base_manifest()
    backend = MuJoCoBackend(seed=manifest.seed)
    from src.simulators.backend_interface import (
        PhysicsEngineType,
        RenderingBackend,
        SimulatorConfig,
        SimulatorType,
    )

    backend.initialize(
        SimulatorConfig(
            simulator_type=SimulatorType.MUJOCO,
            physics_engine=PhysicsEngineType.MUJOCO_PHYSICS,
            rendering_backend=RenderingBackend.HEADLESS,
            headless_mode=True,
            timestep_ms=manifest.timestep_s * 1000.0,
            seed=manifest.seed,
        )
    )
    runner = ScenarioRunner(manifest, backend)
    for entity in manifest.entities:
        runner._spawn_entity(entity)
    return runner


def _hazard_spec(x=10.0, y=5.0):
    return EntitySpec.model_validate(
        {
            "name": "hazard",
            "entity_type": "obstacle",
            "spawn": {"position": [x, y, 0.3], "quaternion_xyzw": [0.0, 0.0, 0.0, 1.0]},
            "collision": {"kind": "box", "box": [0.4, 0.4, 0.4]},
            "visual": {"kind": "color", "color_rgba": [1.0, 0.0, 0.0, 1.0]},
        }
    )


def test_add_entity_registers_and_emits_events(runner):
    runner.add_entity(_hazard_spec())
    assert "hazard" in runner.entity_ids

    ws = runner.build_world_state()
    eids = {e["entity_id"] for e in ws["entities"]}
    assert runner.entity_ids["hazard"] in eids
    kinds = {(e["kind"], tuple(e["entity_ids"])) for e in ws["events"]}
    assert ("entity_added", (runner.entity_ids["hazard"],)) in kinds
    assert any(k == "env_changed" for k, _ in kinds)


def test_added_obstacle_collides_with_agent(runner):
    # hazard spawned overlapping the robot: contacts must occur for >= 1 step
    runner.add_entity(_hazard_spec(x=10.0, y=5.0))
    runner.step(3)
    ws = runner.build_world_state()
    collision_events = [e for e in ws["events"] if e["kind"] == "collision"]
    assert collision_events, "hinted overlap must produce a contact"
    hazard_eid = runner.entity_ids["hazard"]
    pairs = {
        tuple(e["entity_ids"]) for e in collision_events
    }
    assert any(hazard_eid in p for p in pairs)


def test_remove_entity_unregisters_and_emits_events(runner):
    runner.add_entity(_hazard_spec())
    hazard_eid = runner.entity_ids["hazard"]
    runner.remove_entity("hazard")
    assert "hazard" not in runner.entity_ids

    ws = runner.build_world_state()
    eids = {e["entity_id"] for e in ws["entities"]}
    assert runner.entity_ids["robot_1"] in eids
    assert hazard_eid not in eids
    kinds = {e["kind"] for e in ws["events"]}
    assert "entity_removed" in kinds
    assert "env_changed" in kinds


def test_remove_unknown_entity_raises(runner):
    with pytest.raises(KeyError):
        runner.remove_entity("nope")


def test_mutations_preserve_existing_state(runner):
    pose_before = None
    runner.step(2)
    pose_before = runner.build_world_state()["entities"][0]["pose"]["position"]
    runner.add_entity(_hazard_spec(x=9.0, y=5.0))
    ws = runner.build_world_state()
    robot_pose = next(
        e["pose"]["position"]
        for e in ws["entities"]
        if e["entity_id"] == runner.entity_ids["robot_1"]
    )
    assert robot_pose == pytest.approx([pose_before[0], pose_before[1], 0.3], abs=0.05)
