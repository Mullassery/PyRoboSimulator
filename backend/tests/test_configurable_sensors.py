"""`services.sensors`: readings compared with the geometry of a small world."""

import io
import math

import numpy as np
import pytest
from PIL import Image

from services.simulation_engine import SimulationEngine, Vector3
from src.services.sensors import DepthConfig, LidarConfig, RGBConfig, SensorManager, ThermalConfig


@pytest.fixture
def agent():
    """At (100, 100) heading +x. A wall 10 m wide and 2.5 m high, 15 m ahead."""
    engine = SimulationEngine(1, 10, num_obstacles=0, world_bounds=(0, 200, 0, 200))
    wall = {"position": {"x": 120, "y": 100, "z": 0}, "size": {"x": 10, "y": 10, "z": 5}}
    engine.obstacles = [{"id": 0, "type": "wall", **wall}]
    agent = engine.agents[0]
    agent.position = Vector3(100, 100, 0)
    return agent


def _picture(sensor):
    return np.asarray(Image.open(io.BytesIO(sensor.capture_frame()))).astype(int)


def _wall_columns(image):
    brick = image[image.shape[0] // 2 - 2, :, 0] - image[image.shape[0] // 2 - 2, :, 2] > 20
    return np.flatnonzero(brick)


@pytest.mark.parametrize("fov", [40.0, 60.0, 90.0, 120.0])
def test_camera_field_of_view(agent, fov):
    sensor = SensorManager(agent).add_rgb_sensor(RGBConfig("c", agent.id, 30, 400, 300, fov, 60.0))
    image = _picture(sensor)
    assert image.shape == (300, 400, 3)
    columns = _wall_columns(image)
    half = 200 * (5 / 15) / math.tan(math.radians(fov) / 2)
    assert columns[[0, -1]] + [0, 1] == pytest.approx([200 - half, 200 + half], abs=2)


def test_vertical_field_of_view_is_separate(agent):
    config = RGBConfig("c", agent.id, 30, 400, 300, 90.0, 40.0)
    column = _picture(SensorManager(agent).add_rgb_sensor(config))[:, 200]
    brick = np.flatnonzero(column[:, 0] - column[:, 2] > 20)
    scale = 150 / math.tan(math.radians(20))
    # Its top is 1.5 m above the camera and its foot 1 m below.
    assert brick[[0, -1]] + [0, 1] == pytest.approx([150 - scale * 0.1, 150 + scale / 15], abs=2)


def test_exposure_blurs_a_moving_camera(agent):
    sensor = SensorManager(agent).add_rgb_sensor(RGBConfig("c", agent.id, 30, 400, 300, 90.0, 60.0))
    still = _picture(sensor)
    agent.velocity = Vector3(10, 0, 0)
    sensor.set_exposure(0.0)
    assert np.array_equal(_picture(sensor), still)
    sensor.set_exposure(0.2)
    row = _picture(sensor)[148, :, 0]
    assert np.abs(np.diff(row)).max() < np.abs(np.diff(still[148, :, 0])).max() / 2


def test_depth_camera_in_metres(agent):
    sensor = SensorManager(agent).add_depth_sensor(DepthConfig("d", agent.id, 30, 200, 100))
    depth = sensor.capture_depth_map()
    assert depth.shape == (100, 200) and depth.dtype == np.float32
    assert depth[48, 100] == pytest.approx(15)
    assert depth[0, 0] == 300  # sky
    assert sensor.get_depth_at_pixel(100, 48) == pytest.approx(15)
    assert sensor.get_depth_at_pixel(0, 99) == depth[99, 0] != depth[0, 0]
    sensor.set_range(20.0, 50.0)
    near_and_far = sensor.capture_depth_map()
    assert near_and_far[48, 100] == 20 and near_and_far[0, 0] == 50
    with pytest.raises(IndexError):
        sensor.get_depth_at_pixel(200, 0)


@pytest.mark.parametrize("heading", [0.0, math.pi / 2, 2.5])
def test_lidar_is_centred_on_the_heading(agent, heading):
    config = LidarConfig("l", agent.id, 10, 90, 2, 100.0, 90.0, 10.0)
    sensor = SensorManager(agent).add_lidar_sensor(config)
    agent._heading = heading
    points = np.array(sensor.capture_point_cloud())
    assert points.shape == (180, 3)
    ahead = points[90 + 45]  # layer 1 is level
    assert math.atan2(ahead[1], ahead[0]) == pytest.approx(heading)
    distance, hit = sensor.raycast(45, 1)
    assert distance == pytest.approx(np.linalg.norm(ahead))
    assert (distance, hit) == ((pytest.approx(15), True) if heading == 0 else (100.0, False))
    assert points[45][2] < 0 and sensor.raycast(45, 0)[1]  # layer 0 looks at the ground
    with pytest.raises(IndexError):
        sensor.raycast(90, 0)


def test_thermal_camera_in_celsius(agent):
    sensor = SensorManager(agent).add_thermal_sensor(ThermalConfig("t", agent.id, 9, 64, 48))
    image = sensor.capture_thermal_image()
    assert image.shape == (48, 64) and image.dtype == np.float32
    assert image[23, 32] == pytest.approx(21.8, abs=0.05)  # 22 C, emissivity 0.90
    assert image[0, 0] == pytest.approx(20.0, abs=1e-3)
    assert sensor.get_temperature_at_pixel(32, 23) == image[23, 32]
    sensor.set_temperature_range(-20.0, 21.0)
    assert sensor.capture_thermal_image().max() == 21


def test_manager_reads_every_sensor_with_defaults(agent):
    manager = SensorManager(agent)
    assert set(manager.get_all_sensor_readings()) == {"agent_id", "timestamp"}
    for kind in ("rgb", "depth", "lidar", "thermal"):
        getattr(manager, f"add_{kind}_sensor")()
    first, second = (manager.get_all_sensor_readings(timestamp=1.5) for _ in range(2))
    assert first["agent_id"] == agent.id and first["timestamp"] == 1.5
    assert Image.open(io.BytesIO(first["rgb"])).size == (1920, 1080)
    assert first["rgb"] == second["rgb"] and first["lidar"] == second["lidar"]
    assert np.array_equal(first["depth"], second["depth"])
    assert np.array_equal(first["thermal"], second["thermal"])
    assert manager.rgb_sensor.frame_count == 2


def test_wrong_agent_and_impossible_view_are_refused(agent):
    manager = SensorManager(agent)
    with pytest.raises(ValueError, match="configured for agent 7, not agent 0"):
        manager.add_depth_sensor(DepthConfig("d", 7, 30))
    sensor = manager.add_depth_sensor(DepthConfig("d", 0, 30, fov_horizontal=180.0))
    with pytest.raises(ValueError, match="between 0 and 180"):
        sensor.capture_depth_map()
