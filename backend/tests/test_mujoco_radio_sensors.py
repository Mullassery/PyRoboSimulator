"""Task 2.8: GPS generator (geo origin + CEP noise) and thermal image generator
(material emissivity reused from SimulationEngine/noise_models, rendered against
scene entities)."""

import math

import numpy as np
import pytest

from src.models.manifest import SCHEMA_VERSION, ScenarioManifest
from src.services.scenario_runner import ScenarioRunner
from src.simulators.backend_interface import (
    PhysicsEngineType,
    RenderingBackend,
    SimulatorConfig,
    SimulatorType,
)
from src.simulators.mujoco_backend import MuJoCoBackend


def _manifest(sensor_type="rgb", sensor_id="rgb_front", fov=60.0):
    sensor = {
        "sensor_id": sensor_id,
        "sensor_type": sensor_type,
        "rate_hz": 30.0,
        "frame_id": f"robot_1/base/{sensor_id}",
        "mount": {
            "parent_frame": "robot_1/base",
            "position": [0.0, 0.0, 0.0],
            "quaternion_xyzw": [0.0, math.sqrt(0.5), 0.0, math.sqrt(0.5)],
        },
    }
    if sensor_type in ("rgb", "thermal"):
        sensor["calibration"] = {"width": 64, "height": 48, "fov": fov}
    return ScenarioManifest.model_validate(
        {
            "schema_version": SCHEMA_VERSION,
            "scenario_id": "radio-sensors",
            "world_id": "flat-floor",
            "seed": 7,
            "timestep_s": 0.002,
            "duration_s": 2.0,
            "geo_origin": {"lat": 52.0, "lon": 13.0, "altitude": 100.0},
            "entities": [
                {
                    "name": "robot_1",
                    "entity_type": "robot",
                    "spawn": {"position": [10.0, 5.0, 0.3]},
                    "collision": {"kind": "sphere", "radius": 0.2},
                    "visual": {"kind": "color", "color_rgba": [0.2, 0.4, 0.8, 1.0]},
                    "sensors": [sensor],
                },
                {
                    "name": "target_box",
                    "entity_type": "static",
                    "spawn": {"position": [8.5, 4.4, 0.3]},
                    "collision": {"kind": "box", "box": [0.4, 0.4, 0.4]},
                    "visual": {"kind": "color", "color_rgba": [1.0, 0.0, 0.0, 1.0]},
                },
                {
                    "name": "hot_veh",
                    "entity_type": "vehicle",
                    "spawn": {"position": [8.2, 5.0, 0.3]},
                    "collision": {"kind": "box", "box": [0.4, 0.4, 0.4]},
                    "visual": {"kind": "color", "color_rgba": [0.0, 1.0, 0.0, 1.0]},
                },
            ],
        }
    )


@pytest.fixture
def backend():
    return MuJoCoBackend(seed=7)


def _build(manifest):
    b = MuJoCoBackend(seed=manifest.seed)  # noqa: F841
    runner = ScenarioRunner(manifest, MuJoCoBackend(seed=manifest.seed))
    runner._backend.initialize(
        SimulatorConfig(
            simulator_type=SimulatorType.MUJOCO,
            physics_engine=PhysicsEngineType.MUJOCO_PHYSICS,
            rendering_backend=RenderingBackend.HEADLESS,
            headless_mode=True,
            timestep_ms=manifest.timestep_s * 1000.0,
            seed=manifest.seed,
        )
    )
    for entity in manifest.entities:
        runner._spawn_entity(entity)
    return runner


# ---------------- GPS ----------------

_M_PER_DEG = 111320.0


def test_gps_converts_pose_with_geo_origin():
    runner = _build(_manifest())
    backend = runner._backend
    lat, lon, alt = 52.0, 13.0, 100.0
    backend.set_geo_origin(lat=lat, lon=lon, alt=alt)

    robot_pose = backend.get_robot_state("robot_1").position
    data = backend.get_gps_data("robot_1", cep_m=0.0)
    # +x maps to east (lon), +y to north (lat), +z to altitude
    expected_lat = lat + robot_pose[1] / _M_PER_DEG
    expected_lon = lon + robot_pose[0] / (_M_PER_DEG * math.cos(math.radians(lat)))
    assert data["lat"] == pytest.approx(expected_lat, abs=1e-9)
    assert data["lon"] == pytest.approx(expected_lon, abs=1e-9)
    assert data["alt"] == pytest.approx(alt + robot_pose[2], abs=1e-9)
    assert data["cep_m"] == 0.0


def test_gps_altitude_starts_at_the_manifest_origin():
    backend = ScenarioRunner.from_manifest(_manifest())._backend
    height = backend.get_robot_state("robot_1").position[2]
    assert backend.get_gps_data("robot_1", cep_m=0.0)["alt"] == pytest.approx(100.0 + height)


def test_gps_deterministic_with_same_seed():
    m1 = _manifest()
    r1 = _build(m1)
    m2 = _manifest()
    r2 = _build(m2)
    r1.step(1)
    r2.step(1)
    g1 = r1._backend.get_gps_data("robot_1")
    g2 = r2._backend.get_gps_data("robot_1")
    assert g1["lat"] == g2["lat"]
    assert g1["lon"] == g2["lon"]


def test_gps_noise_bounded_by_cep():
    r = _build(_manifest())
    g0 = r._backend.get_gps_data("robot_1", cep_m=0.0)
    g = r._backend.get_gps_data("robot_1", cep_m=2.0)
    dy = (g["lat"] - g0["lat"]) * _M_PER_DEG
    dx = (g["lon"] - g0["lon"]) * _M_PER_DEG * math.cos(math.radians(52.0))
    r_err = math.hypot(dx, dy)
    # CEP 2 m -> sigma = cep / 1.1774; 3-sigma radial envelope ~ 5x
    assert r_err < 2.0 * 3.0 / 1.1774


# ---------------- thermal ----------------


def test_thermal_render_hot_items_and_background(backend):
    runner = _build(_manifest(sensor_type="thermal", sensor_id="thermal_cam"))
    runner._backend.enable_rendering() if hasattr(runner._backend, "enable_rendering") else None
    runner.step(1)
    data = runner._backend.get_thermal_image("robot_1", "thermal_cam")
    img = np.asarray(data["image"])
    assert img.dtype == np.float32
    assert img.shape == (48, 64)
    # background near 20 degC is present (ground; static bodies stay ambient)
    assert img.min() < 21.0
    # the vehicle (30 degC hot body in front) is clearly visible
    assert img.max() > 28.5
    assert data["ambient_temp_c"] == pytest.approx(20.0)


def test_thermal_deterministic_with_same_seed():
    r1 = _build(_manifest(sensor_type="thermal", sensor_id="thermal_cam"))
    r1._backend.enable_rendering()
    r1.step(1)
    r2 = _build(_manifest(sensor_type="thermal", sensor_id="thermal_cam"))
    r2._backend.enable_rendering()
    r2.step(1)
    a = np.asarray(r1._backend.get_thermal_image("robot_1", "thermal_cam")["image"])
    b = np.asarray(r2._backend.get_thermal_image("robot_1", "thermal_cam")["image"])
    assert np.array_equal(a, b)


def test_thermal_hot_pixel_matches_projected_vehicle_bearing():
    runner = _build(_manifest(sensor_type="thermal", sensor_id="thermal_cam", fov=60.0))
    backend = runner._backend
    runner.step(1)
    data = backend.get_thermal_image("robot_1", "thermal_cam")
    img = np.asarray(data["image"])
    hot = img > 28.5
    assert hot.any()
    col_idx = np.indices(hot.shape)[1][hot].mean()
    row_idx = np.indices(hot.shape)[0][hot].mean()
    assert col_idx == pytest.approx(31.5, abs=2.5)
    assert row_idx == pytest.approx(23.5, abs=4.0)


def test_get_sensor_data_thermal_branch():
    runner = _build(_manifest(sensor_type="thermal", sensor_id="thermal_cam"))
    runner._backend.enable_rendering()
    runner.step(1)
    sd = runner._backend.get_sensor_data("robot_1", "thermal_cam")
    assert "image" in sd.raw_data
    assert "rgb" not in sd.raw_data
    assert sd.raw_data["timestamp"] == pytest.approx(runner._backend._data.time)


def test_get_sensor_data_gps_branch():
    runner = _build(_manifest(sensor_type="gps", sensor_id="gps_antenna"))
    runner.step(1)
    sd = runner._backend.get_sensor_data("robot_1", "gps_antenna")
    assert "lat" in sd.raw_data and "lon" in sd.raw_data
