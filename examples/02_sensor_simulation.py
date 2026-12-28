"""Depth, LiDAR and IMU of a robot in MuJoCo, looking at a box 3 m ahead.

Needs a checkout of the repository and: pip install -e ".[physics]" in backend/
Without a screen, also set MUJOCO_GL=egl (GPU) or MUJOCO_GL=osmesa (libosmesa6).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import numpy as np  # noqa: E402

from src.simulators.backend_interface import (  # noqa: E402
    CameraConfig,
    IMUConfig,
    LidarConfig,
    PhysicsEngineType,
    RenderingBackend,
    RobotConfig,
    RobotType,
    SensorType,
    SimulatorConfig,
    SimulatorType,
)
from src.simulators.mujoco_backend import MuJoCoBackend  # noqa: E402

backend = MuJoCoBackend(seed=1)
backend.initialize(
    SimulatorConfig(
        simulator_type=SimulatorType.MUJOCO,
        physics_engine=PhysicsEngineType.MUJOCO_PHYSICS,
        rendering_backend=RenderingBackend.HEADLESS,
        headless_mode=True,
        timestep_ms=2.0,
    )
)

# Sizes of primitives are half lengths: a robot 0.4 m long, and a wall whose
# near side is 3 m from the robot's centre
backend.spawn_robot(
    RobotConfig("robot", RobotType.WHEELED_UGV, "primitive:box:0.2,0.2,0.1", (0.0, 0.0, 0.1))
)
upright = (0.0, 0.0, 0.0, 1.0)
backend.spawn_object(
    "wall", "primitive:box:0.5,2.0,1.0", (3.5, 0.0, 1.0), upright, metadata={"static": True}
)
backend.attach_sensor("robot", LidarConfig("lidar", SensorType.LIDAR, "base", num_beams=360))
backend.attach_sensor("robot", IMUConfig("imu", SensorType.IMU, "base"))
backend.attach_sensor(
    "robot",
    CameraConfig(
        "depth",
        SensorType.DEPTH_CAMERA,
        "base",
        rotation=(0.5, -0.5, -0.5, 0.5),  # look ahead; unrotated, a camera looks down
        width=64,
        height=48,
        fov=60.0,
    ),
)
backend.step(500)

ranges = backend.get_lidar_scan("robot", "lidar")["ranges"]
print(f"LiDAR: {ranges[0]:.2f} m ahead, {np.isfinite(ranges).sum()} of {len(ranges)} beams hit")
print(f"IMU at rest: {np.round(backend.get_imu_data('robot', 'imu')['accel'], 2)} m/s^2")
depth = backend.get_camera_image("robot", "depth", include_depth=True)["depth"]
print(f"Depth image {depth.shape}: {depth[23, 32]:.2f} m ahead")
