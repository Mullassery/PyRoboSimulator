"""Sensors with a resolution, field of view and range of your choice.

They look at the world of the agent that carries them and report exactly what
is there. ``simulation_engine.Agent.generate_*`` makes the same readings at one
fixed size, with the noise and faults of real devices.
"""

import io
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from src.services.scene_geometry import camera_view, cast_rays

if TYPE_CHECKING:
    from src.services.simulation_engine import Agent


@dataclass
class SensorConfig:
    """Base sensor configuration."""

    sensor_id: str
    agent_id: int
    update_frequency: int  # Hz


@dataclass
class RGBConfig(SensorConfig):
    """RGB camera configuration."""

    width: int = 1920
    height: int = 1080
    fov_horizontal: float = 90.0  # degrees
    fov_vertical: float = 60.0
    exposure_time: float = 0.033  # 30ms for 30fps


@dataclass
class DepthConfig(SensorConfig):
    """Depth camera configuration."""

    width: int = 512
    height: int = 512
    min_range: float = 0.1  # meters
    max_range: float = 300.0  # 300 meters
    fov_horizontal: float = 90.0


@dataclass
class LidarConfig(SensorConfig):
    """Lidar configuration."""

    num_rays_horizontal: int = 512
    num_layers_vertical: int = 16
    max_range: float = 300.0  # meters
    fov_horizontal: float = 360.0  # degrees
    fov_vertical: float = 30.0


@dataclass
class ThermalConfig(SensorConfig):
    """Thermal camera configuration."""

    width: int = 256
    height: int = 256
    min_temp: float = -20.0  # Celsius
    max_temp: float = 60.0
    fov_horizontal: float = 60.0


def _check_owner(config: SensorConfig, agent: "Agent") -> None:
    if config.agent_id != agent.id:
        raise ValueError(
            f"sensor {config.sensor_id!r} is configured for agent {config.agent_id}, "
            f"not agent {agent.id}"
        )


def _check_pixel(x: int, y: int, width: int, height: int) -> None:
    if not (0 <= x < width and 0 <= y < height):
        raise IndexError(f"pixel ({x}, {y}) is outside the {width}x{height} image")


class RGBSensor:
    """RGB camera looking where its agent is heading."""

    def __init__(self, config: RGBConfig, agent: "Agent"):
        """Mount a camera on an agent."""
        _check_owner(config, agent)
        self.config = config
        self.agent = agent
        self.frame_count = 0

    def capture_frame(self) -> bytes:
        """Take a picture (JPEG), blurred by the agent's motion during the exposure."""
        c = self.config
        image = self.agent.picture(
            c.width, c.height, c.fov_horizontal, c.fov_vertical, c.exposure_time
        )
        buffer = io.BytesIO()
        picture = Image.fromarray(np.rint(image).astype(np.uint8))
        # Full colour resolution, so that edges stay where they are
        picture.save(buffer, format="JPEG", quality=90, subsampling=0)
        self.frame_count += 1
        return buffer.getvalue()

    def set_exposure(self, exposure_time: float) -> None:
        """Set the exposure time in seconds."""
        self.config.exposure_time = exposure_time

    def set_fov(self, horizontal: float, vertical: float) -> None:
        """Set the field of view in degrees."""
        self.config.fov_horizontal = horizontal
        self.config.fov_vertical = vertical


class DepthSensor:
    """Depth camera looking where its agent is heading."""

    def __init__(self, config: DepthConfig, agent: "Agent"):
        """Mount a depth camera on an agent."""
        _check_owner(config, agent)
        self.config = config
        self.agent = agent
        self.frame_count = 0

    def _depth(self) -> np.ndarray[Any, Any]:
        c, agent = self.config, self.agent
        view = camera_view(
            agent.surroundings(),
            agent.sensor_origin(),
            agent.heading(),
            c.width,
            c.height,
            c.max_range,
            c.fov_horizontal,
        )
        return np.asarray(np.maximum(view.depth, np.float32(c.min_range)))

    def capture_depth_map(self) -> np.ndarray[Any, Any]:
        """Depth along the viewing axis in metres (height x width, float32).

        `max_range` where there is nothing, `min_range` for anything nearer.
        """
        depth_map = self._depth()
        self.frame_count += 1
        return depth_map

    def get_depth_at_pixel(self, x: int, y: int) -> float:
        """Depth in metres at column `x`, row `y`."""
        _check_pixel(x, y, self.config.width, self.config.height)
        return float(self._depth()[y, x])

    def set_range(self, min_range: float, max_range: float) -> None:
        """Set the nearest and farthest distance measured, in metres."""
        self.config.min_range = min_range
        self.config.max_range = max_range


class LidarSensor:
    """LiDAR whose horizontal field of view is centred on its agent's heading."""

    def __init__(self, config: LidarConfig, agent: "Agent"):
        """Mount a LiDAR on an agent."""
        _check_owner(config, agent)
        self.config = config
        self.agent = agent
        self.frame_count = 0

    def _directions(
        self, rays: np.ndarray[Any, Any], layers: np.ndarray[Any, Any]
    ) -> np.ndarray[Any, Any]:
        """Unit vectors of beams in world axes. Rays turn to the left, layers go up."""
        c = self.config
        vertical = np.radians((layers / c.num_layers_vertical - 0.5) * c.fov_vertical)
        horizontal = self.agent.heading() + np.radians(
            (rays / c.num_rays_horizontal - 0.5) * c.fov_horizontal
        )
        flat = np.cos(vertical)
        return np.column_stack(
            [flat * np.cos(horizontal), flat * np.sin(horizontal), np.sin(vertical)]
        )

    def _distances(self, directions: np.ndarray[Any, Any]) -> np.ndarray[Any, Any]:
        agent = self.agent
        return cast_rays(
            agent.surroundings(), agent.sensor_origin(), directions, self.config.max_range
        )

    def capture_point_cloud(self) -> List[Tuple[float, float, float]]:
        """One scan, layer by layer.

        Points are in metres from the sensor, in world axes. A beam that meets
        nothing gives a point at `max_range`.
        """
        c = self.config
        layers = np.repeat(np.arange(c.num_layers_vertical), c.num_rays_horizontal)
        rays = np.tile(np.arange(c.num_rays_horizontal), c.num_layers_vertical)
        beams = self._directions(rays, layers)
        points = beams * self._distances(beams)[:, None]
        self.frame_count += 1
        return [(x, y, z) for x, y, z in points.tolist()]

    def raycast(self, ray_index: int, layer_index: int) -> Tuple[float, bool]:
        """Distance in metres of one beam of the scan, and whether it hit anything.

        A beam that meets nothing gives (`max_range`, False).
        """
        c = self.config
        if not (
            0 <= ray_index < c.num_rays_horizontal and 0 <= layer_index < c.num_layers_vertical
        ):
            raise IndexError(f"the scan has no beam {ray_index} in layer {layer_index}")
        beam = self._directions(np.array([ray_index]), np.array([layer_index]))
        distance = float(self._distances(beam)[0])
        return distance, distance < c.max_range

    def set_fov(self, horizontal: float, vertical: float) -> None:
        """Set the field of view in degrees."""
        self.config.fov_horizontal = horizontal
        self.config.fov_vertical = vertical


class ThermalSensor:
    """Thermal camera looking where its agent is heading."""

    def __init__(self, config: ThermalConfig, agent: "Agent"):
        """Mount a thermal camera on an agent."""
        _check_owner(config, agent)
        self.config = config
        self.agent = agent
        self.frame_count = 0

    def _temperatures(self) -> np.ndarray[Any, Any]:
        c = self.config
        image = self.agent.temperatures(c.width, c.height, c.fov_horizontal)
        return np.asarray(np.clip(image, c.min_temp, c.max_temp), dtype=np.float32)

    def capture_thermal_image(self) -> np.ndarray[Any, Any]:
        """Apparent temperatures in Celsius (height x width, float32)."""
        image = self._temperatures()
        self.frame_count += 1
        return image

    def get_temperature_at_pixel(self, x: int, y: int) -> float:
        """Apparent temperature in Celsius at column `x`, row `y`."""
        _check_pixel(x, y, self.config.width, self.config.height)
        return float(self._temperatures()[y, x])

    def set_temperature_range(self, min_temp: float, max_temp: float) -> None:
        """Set the lowest and highest temperature measured, in Celsius."""
        self.config.min_temp = min_temp
        self.config.max_temp = max_temp


class SensorManager:
    """The sensors one agent carries."""

    def __init__(self, agent: "Agent"):
        """Prepare to mount sensors on an agent, such as `engine.agents[0]`."""
        self.agent = agent
        self.agent_id = agent.id
        self.rgb_sensor: Optional[RGBSensor] = None
        self.depth_sensor: Optional[DepthSensor] = None
        self.lidar_sensor: Optional[LidarSensor] = None
        self.thermal_sensor: Optional[ThermalSensor] = None

    def add_rgb_sensor(self, config: Optional[RGBConfig] = None) -> RGBSensor:
        """Add RGB camera.

        Args:
            config: RGBConfig (uses defaults if None)

        Returns:
            Configured RGB sensor
        """
        if config is None:
            config = RGBConfig(sensor_id="rgb", agent_id=self.agent_id, update_frequency=30)
        self.rgb_sensor = RGBSensor(config, self.agent)
        return self.rgb_sensor

    def add_depth_sensor(self, config: Optional[DepthConfig] = None) -> DepthSensor:
        """Add depth camera.

        Args:
            config: DepthConfig (uses defaults if None)

        Returns:
            Configured depth sensor
        """
        if config is None:
            config = DepthConfig(sensor_id="depth", agent_id=self.agent_id, update_frequency=30)
        self.depth_sensor = DepthSensor(config, self.agent)
        return self.depth_sensor

    def add_lidar_sensor(self, config: Optional[LidarConfig] = None) -> LidarSensor:
        """Add lidar.

        Args:
            config: LidarConfig (uses defaults if None)

        Returns:
            Configured lidar sensor
        """
        if config is None:
            config = LidarConfig(sensor_id="lidar", agent_id=self.agent_id, update_frequency=30)
        self.lidar_sensor = LidarSensor(config, self.agent)
        return self.lidar_sensor

    def add_thermal_sensor(self, config: Optional[ThermalConfig] = None) -> ThermalSensor:
        """Add thermal camera.

        Args:
            config: ThermalConfig (uses defaults if None)

        Returns:
            Configured thermal sensor
        """
        if config is None:
            config = ThermalConfig(
                sensor_id="thermal",
                agent_id=self.agent_id,
                update_frequency=30,
            )
        self.thermal_sensor = ThermalSensor(config, self.agent)
        return self.thermal_sensor

    def get_all_sensor_readings(self, timestamp: Optional[float] = None) -> Dict[str, Any]:
        """Get readings from all installed sensors.

        Args:
            timestamp: Simulation time to put on them, such as `engine.current_time`

        Returns:
            Dictionary with sensor readings
        """
        readings: Dict[str, Any] = {
            "agent_id": self.agent_id,
            "timestamp": timestamp,
        }

        if self.rgb_sensor:
            readings["rgb"] = self.rgb_sensor.capture_frame()

        if self.depth_sensor:
            readings["depth"] = self.depth_sensor.capture_depth_map()

        if self.lidar_sensor:
            readings["lidar"] = self.lidar_sensor.capture_point_cloud()

        if self.thermal_sensor:
            readings["thermal"] = self.thermal_sensor.capture_thermal_image()

        return readings
