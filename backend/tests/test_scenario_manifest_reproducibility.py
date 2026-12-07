"""Task 2.2: deterministic, seeded MuJoCo scenario building from a manifest."""

import uuid

import pytest

from src.models.manifest import SCHEMA_VERSION, ScenarioManifest


def _manifest(actor_type: str = "vehicle", dynamic: bool = True) -> ScenarioManifest:
    return ScenarioManifest.model_validate(
        {
            "schema_version": SCHEMA_VERSION,
            "scenario_id": "urban_pothole_run",
            "world_id": "world-001",
            "seed": 7,
            "timestep_s": 0.002,
            "duration_s": 2.0,
            "entities": [
                {
                    "name": "pothole_a",
                    "entity_type": "static",
                    "spawn": {
                        "position": [12.0, 5.0, 0.1],
                        "quaternion_xyzw": [0.0, 0.0, 0.0, 1.0],
                    },
                    "collision": {"kind": "box", "box": [0.4, 0.4, 0.2]},
                    "visual": {"kind": "color", "color_rgba": [0.1, 0.1, 0.1, 1.0]},
                },
                {
                    "name": actor_type,
                    "entity_type": actor_type,
                    "spawn": {"position": [10.0, 5.0, 0.3]},
                    "collision": {"kind": "sphere", "radius": 0.2},
                    "visual": {"kind": "color", "color_rgba": [0.2, 0.4, 0.8, 1.0]},
                },
            ],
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


def test_same_manifest_yields_identical_entity_registry_and_state(mujoco_backend_cls):
    m = _manifest()
    r1 = _build(m, mujoco_backend_cls)
    r2 = _build(m, mujoco_backend_cls)

    reg1 = dict(r1.entity_ids)
    reg2 = dict(r2.entity_ids)
    assert reg1 == reg2
    # entity_id is deterministic: ent:<uuid5(seed, name)>
    expected = "ent:" + str(uuid.uuid5(uuid.UUID(int=m.seed), "pothole_a"))
    assert reg1["pothole_a"] == expected

    for name in ("pothole_a", "vehicle"):
        s1 = r1.state_of(name)
        s2 = r2.state_of(name)
        assert s1.position == pytest.approx(s2.position, abs=1e-9)
        assert s1.timestamp == pytest.approx(s2.timestamp, abs=1e-9)


def test_spawn_positions_match_manifest(mujoco_backend_cls):
    m = _manifest()
    r = _build(m, mujoco_backend_cls)
    veh = r.state_of("vehicle")
    assert veh.position == pytest.approx((10.0, 5.0, 0.3), abs=1e-6)
    hole = r.state_of("pothole_a")
    assert hole.position == pytest.approx((12.0, 5.0, 0.1), abs=1e-6)


def test_unknown_entity_state_raises(mujoco_backend_cls):
    m = _manifest()
    r = _build(m, mujoco_backend_cls)
    with pytest.raises(KeyError):
        r.state_of("nobody")


def test_different_seed_changes_entity_ids(mujoco_backend_cls):
    m1 = _manifest()
    m2 = _manifest()
    d = m2.to_dict()
    d["seed"] = 8
    m2 = ScenarioManifest.from_dict(d)
    r1 = _build(m1, mujoco_backend_cls)
    r2 = _build(m2, mujoco_backend_cls)
    assert r1.entity_ids != r2.entity_ids
