"""Paths that raised, or silently lost data, because nothing had called them."""

import pytest

from src.models.manifest import SCHEMA_VERSION, ScenarioManifest


@pytest.mark.parametrize("kind", ["rgb", "depth", "lidar", "imu"])
def test_a_robot_with_each_sensor_can_be_built_and_stepped(kind):
    pytest.importorskip("mujoco")
    from src.services.scenario_runner import ScenarioRunner

    manifest = ScenarioManifest.model_validate(
        {
            "schema_version": SCHEMA_VERSION,
            "scenario_id": "one_sensor",
            "world_id": "world-001",
            "seed": 7,
            "timestep_s": 0.002,
            "duration_s": 1.0,
            "entities": [
                {
                    "name": "robot",
                    "entity_type": "robot",
                    "spawn": {"position": [0.0, 0.0, 0.3]},
                    "collision": {"kind": "box", "box": [0.4, 0.4, 0.2]},
                    "sensors": [
                        {
                            "sensor_id": "s1",
                            "sensor_type": kind,
                            "rate_hz": 10.0,
                            "frame_id": "robot/s1",
                        }
                    ],
                }
            ],
        }
    )
    runner = ScenarioRunner.from_manifest(manifest)
    runner.step()
    assert "s1" in str(runner.calibrations())


def test_relationship_with_someone_new():
    from src.services.agent_memory import AgentMemory

    memory = AgentMemory("robot")
    memory.update_relationship("stranger", trust_delta=0.1)
    assert memory.relationships["stranger"].relationship_type == "unknown"


def test_traffic_lights_learned_from_the_map_are_kept():
    from src.ari import ARIConfig, ARIDiscoveryEngine, ARIOrchestrator, DiscoverySource

    config = ARIConfig(
        enable_youtube_learning=False,
        enable_elevation_learning=False,
        enable_weather_learning=False,
        enable_traffic_learning=False,
    )
    osm = {"infrastructure": {"traffic_signals": 25}}
    engine = ARIDiscoveryEngine({DiscoverySource.OPENSTREETMAP: lambda *_: osm})
    learner = ARIOrchestrator(config, discovery_engine=engine)
    knowledge = learner.learn_region("Shibuya", "Japan", (35.66, 139.7))
    assert knowledge.infrastructure.traffic_lights == pytest.approx(0.25)


def test_narrative_context_starts_out_not_started():
    from src.narratives.narrative_definitions import NarrativeExecutionContext

    fields = NarrativeExecutionContext.__dataclass_fields__
    assert fields["execution_state"].default == "not_started"


def test_progress_panel_renders_goals():
    pytest.importorskip("textual")
    from types import SimpleNamespace

    from src.analytics.cli_dashboard import ProgressPanel

    collector = SimpleNamespace(
        get_latest_simulation_metrics=lambda: SimpleNamespace(goals_completed=1),
        get_narrative_metrics=lambda: SimpleNamespace(
            goal_progress={"a": 1.0, "b": 0.0},
            total_sequences=0,
            total_events=0,
        ),
    )
    assert "50.0%" in str(ProgressPanel(collector).render().renderable)
