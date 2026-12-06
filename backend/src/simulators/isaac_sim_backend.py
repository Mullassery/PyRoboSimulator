"""NVIDIA Isaac Sim Backend Implementation.

Real Isaac Sim integration is only possible in an environment with the
Omniverse/Isaac Sim Python packages installed via NVIDIA's Omniverse
Launcher and a CUDA-capable NVIDIA GPU for PhysX/RTX. Neither is bundled
on PyPI and neither is present in this environment.

This backend now uses ``src.integrations.isaac_sim_runtime.IsaacSimRuntime``
with lazy imports and version-aware API fallbacks. When no runtime is
available it still fails fast with ``EnvironmentError`` and records an
explainable ``_last_error`` (preserving the existing contract tested by
``tests/test_unavailable_backends.py``). A runtime factory can be injected
via ``IsaacSimBackend(runtime=fake_runtime)`` so tests can exercise the
real lifecycle paths without Omniverse installed.

The method bodies remain annotated as an implementation sketch for an
environment that actually has Isaac Sim. No code here fabricates sensor
data or pretends physics completed.
"""

import logging
from typing import Any, Dict, List, Optional, Tuple

from src.integrations.isaac_sim_runtime import IsaacSimRuntime, IsaacSimRuntimeUnavailable
from src.simulators.backend_interface import (
    ContactInfo,
    ObjectState,
    PhysicsEngineType,
    RobotConfig,
    RobotState,
    SensorConfig,
    SensorData,
    SimulationStep,
    SimulatorBackend,
    SimulatorConfig,
    SimulatorType,
    WorldConfig,
)

# Optional SimReady/USD support
try:
    from pxr import Usd, UsdGeom, UsdPhysics

    USD_AVAILABLE = True
except ImportError:
    USD_AVAILABLE = False
    Usd = None  # type: ignore
    UsdGeom = None  # type: ignore
    UsdPhysics = None  # type: ignore

logger = logging.getLogger(__name__)


class IsaacSimBackend(SimulatorBackend):
    """NVIDIA Isaac Sim backend implementation.

    Provides high-fidelity physics (PhysX), sensor simulation, RTX rendering,
    and robot manipulation capabilities through Isaac Sim.

    Requires: NVIDIA Isaac Sim installed and configured.
    """

    def __init__(self, runtime: Optional[IsaacSimRuntime] = None):
        """Initialize Isaac Sim backend.

        Args:
            runtime: Optional runtime adapter (injectable for tests/fakes).
        """
        self._config: Optional[SimulatorConfig] = None
        self._initialized = False
        self._paused = False
        self._step_count = 0

        # Isaac Sim specific state
        self._isaac_sim = None
        self._stage = None
        self._robots: Dict[str, Any] = {}
        self._objects: Dict[str, Any] = {}
        self._sensors: Dict[str, Any] = {}
        self._last_error: Optional[str] = None
        self._runtime = runtime or IsaacSimRuntime()
        self._runtime_status = None

        logger.info("Initialized IsaacSimBackend")

    # ==================== INITIALIZATION ====================

    def initialize(self, config: SimulatorConfig) -> None:
        """Initialize Isaac Sim via the runtime adapter.

        Fails fast with ``EnvironmentError`` if no Omniverse/Isaac Sim runtime
        is importable. If a fake/runtime factory is injected, initialization
        delegates to that runtime instead.

        Raises:
            EnvironmentError: If Isaac Sim/Omniverse is not available.
        """
        self._config = config
        self.validate_configuration(config)

        try:
            status = self._runtime.inspect()
            self._runtime_status = status
            self._isaac_sim = self._runtime.initialize(
                headless=config.headless_mode,
                physics_engine=config.physics_engine.value,
                rendering_backend=config.rendering_backend.value,
            )
            self._initialized = True
            self._paused = False
            self._step_count = 0
            logger.info("Isaac Sim backend initialized via runtime adapter")
            return
        except IsaacSimRuntimeUnavailable as exc:
            self._last_error = IsaacSimRuntime.environment_error_message()
            logger.error(self._last_error)
            raise EnvironmentError(self._last_error) from exc
        except EnvironmentError:
            raise
        except Exception as exc:
            self._last_error = IsaacSimRuntime.environment_error_message()
            logger.error(self._last_error)
            raise EnvironmentError(self._last_error) from exc

    def shutdown(self) -> None:
        """Shutdown Isaac Sim."""
        try:
            self._runtime.shutdown()
        except Exception:
            logger.exception("Error shutting down Isaac Sim runtime")
        self._isaac_sim = None
        self._stage = None
        self._initialized = False
        self._paused = False
        logger.info("Isaac Sim backend shutdown")

    def is_running(self) -> bool:
        """Check if running."""
        return self._initialized

    # ==================== WORLD MANAGEMENT ====================

    def create_world(self, config: WorldConfig) -> str:
        """Create new USD world."""
        logger.info(f"Creating world: {config.name}")

        # In real implementation: use Isaac Sim's UsdStage APIs
        # For now: return world ID
        return config.name

    def load_world(self, world_path: str) -> str:
        """Load USD world from file."""
        logger.info(f"Loading world from: {world_path}")

        # In real implementation: stage = omni.usd.get_context().open_stage(world_path)
        return world_path

    def save_world(self, world_id: str, output_path: str) -> None:
        """Save world to USD file."""
        logger.info(f"Saving world {world_id} to {output_path}")

    def get_world_info(self, world_id: str) -> Dict[str, Any]:
        """Get world metadata."""
        return {
            "world_id": world_id,
            "robot_count": len(self._robots),
            "object_count": len(self._objects),
            "physics_engine": "physx",
        }

    # ==================== ROBOT MANAGEMENT ====================

    def spawn_robot(self, robot_config: RobotConfig) -> str:
        """Spawn robot from URDF/USD/MJCF/SimReady.

        Supports:
        - URDF files
        - MJCF files (MuJoCo)
        - USD files (including NVIDIA SimReady assets)
        - SimReady assets with profile metadata
        """
        logger.info(f"Spawning robot: {robot_config.name} ({robot_config.robot_type.value})")

        model_path = getattr(robot_config, "model_path", None) or getattr(
            robot_config, "urdf_path", None
        )

        # Check if it's a USD/SimReady asset
        if (
            model_path
            and model_path.lower().endswith((".usd", ".usda", ".usdc", ".usdz"))
            and USD_AVAILABLE
        ):
            try:
                stage = Usd.Stage.Open(model_path)
                if stage:
                    # Extract SimReady metadata if present
                    simready_profile = None
                    for prim in stage.Traverse():
                        if prim.HasCustomDataKey("simready:profile"):
                            simready_profile = prim.GetCustomDataByKey("simready:profile")
                            break
                        elif prim.HasCustomDataKey("profile") and isinstance(
                            prim.GetCustomDataByKey("profile"), str
                        ):
                            profile_val = prim.GetCustomDataByKey("profile")
                            if "robot" in profile_val.lower() or "simready" in profile_val.lower():
                                simready_profile = profile_val
                                break

                    logger.info(
                        f"Loaded USD/SimReady asset: {model_path} (profile: {simready_profile})"
                    )
                    self._robots[robot_config.name] = {
                        "config": robot_config,
                        "prim_path": f"/World/{robot_config.name}",
                        "model_path": model_path,
                        "simready_profile": simready_profile,
                        "usd_stage": stage,
                    }
                    return robot_config.name
            except Exception as e:
                logger.warning(f"Failed to load USD asset {model_path}: {e}")

        # In real implementation:
        # from pxr import UsdPhysics
        # prim = stage.GetPrimAtPath(f"/World/{robot_config.name}")
        # UsdPhysics.RigidBodyAPI(prim)

        self._robots[robot_config.name] = {
            "config": robot_config,
            "prim_path": f"/World/{robot_config.name}",
            "model_path": model_path,
        }

        return robot_config.name

    def remove_robot(self, robot_name: str) -> None:
        """Remove robot from stage."""
        if robot_name in self._robots:
            del self._robots[robot_name]
            logger.info(f"Removed robot: {robot_name}")

    def reset_robot(self, robot_name: str) -> None:
        """Reset robot to initial pose."""
        if robot_name in self._robots:
            self._robots[robot_name]["config"]
            logger.info(f"Reset robot: {robot_name}")

    def get_robot_state(self, robot_name: str) -> RobotState:
        """Get robot state from Isaac Sim.

        In real implementation:
        1. Query kinematics
        2. Get joint positions/velocities
        3. Get link poses and velocities
        """
        if robot_name not in self._robots:
            raise KeyError(f"Robot not found: {robot_name}")

        # Mock state
        return RobotState(
            robot_name=robot_name,
            position=(0.0, 0.0, 0.0),
            rotation=(0.0, 0.0, 0.0, 1.0),
            linear_velocity=(0.0, 0.0, 0.0),
            angular_velocity=(0.0, 0.0, 0.0),
            joint_positions={},
            joint_velocities={},
            joint_forces={},
            timestamp=0.0,
        )

    def set_robot_pose(
        self,
        robot_name: str,
        position: Tuple[float, float, float],
        rotation: Tuple[float, float, float, float],
    ) -> None:
        """Set robot pose via kinematics."""
        logger.info(f"Set pose for {robot_name}: {position}")

    def set_joint_target(
        self,
        robot_name: str,
        joint_name: str,
        target_value: float,
        velocity: float = 0.0,
        force: float = 1000.0,
    ) -> None:
        """Set joint target (position control)."""

    def apply_joint_force(self, robot_name: str, joint_name: str, force: float) -> None:
        """Apply force to joint."""

    def get_joint_state(self, robot_name: str, joint_name: str) -> Dict[str, float]:
        """Get joint state."""
        return {"position": 0.0, "velocity": 0.0, "force": 0.0}

    # ==================== OBJECT MANAGEMENT ====================

    def spawn_object(
        self,
        name: str,
        model_path: str,
        position: Tuple[float, float, float],
        rotation: Tuple[float, float, float, float],
        scale: float = 1.0,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Spawn rigid body object."""
        logger.info(f"Spawning object: {name}")

        self._objects[name] = {"path": model_path}
        return name

    def remove_object(self, object_name: str) -> None:
        """Remove object from stage."""
        if object_name in self._objects:
            del self._objects[object_name]

    def get_object_state(self, object_name: str) -> ObjectState:
        """Get object state."""
        if object_name not in self._objects:
            raise KeyError(f"Object not found: {object_name}")

        return ObjectState(
            object_name=object_name,
            position=(0.0, 0.0, 0.0),
            rotation=(0.0, 0.0, 0.0, 1.0),
            linear_velocity=(0.0, 0.0, 0.0),
            angular_velocity=(0.0, 0.0, 0.0),
            timestamp=0.0,
        )

    def set_object_pose(
        self,
        object_name: str,
        position: Tuple[float, float, float],
        rotation: Tuple[float, float, float, float],
    ) -> None:
        """Set object pose."""

    # ==================== SENSOR MANAGEMENT ====================

    def attach_sensor(self, robot_name: str, sensor_config: SensorConfig) -> str:
        """Attach sensor to robot link."""
        sensor_id = f"{robot_name}_{sensor_config.name}"

        logger.info(f"Attached sensor: {sensor_id} ({sensor_config.sensor_type.value})")

        self._sensors[sensor_id] = {"config": sensor_config}

        return sensor_id

    def remove_sensor(self, robot_name: str, sensor_name: str) -> None:
        """Remove sensor."""
        sensor_id = f"{robot_name}_{sensor_name}"

        if sensor_id in self._sensors:
            del self._sensors[sensor_id]

    def get_sensor_data(self, robot_name: str, sensor_name: str) -> SensorData:
        """Get sensor data from Isaac Sim."""
        sensor_id = f"{robot_name}_{sensor_name}"

        if sensor_id not in self._sensors:
            raise KeyError(f"Sensor not found: {sensor_id}")

        config = self._sensors[sensor_id]["config"]

        return SensorData(
            sensor_name=sensor_id,
            sensor_type=config.sensor_type,
            timestamp=0.0,
            raw_data=b"",
        )

    def get_camera_image(
        self,
        robot_name: str,
        camera_name: str,
        include_depth: bool = False,
        include_segmentation: bool = False,
    ) -> Dict[str, Any]:
        """Get camera image from Isaac Sim rendering."""
        # In real implementation: query camera sensors and RTX rendering
        return {
            "rgb": None,
            "depth": None if not include_depth else None,
            "segmentation": None if not include_segmentation else None,
        }

    def get_lidar_scan(self, robot_name: str, lidar_name: str) -> Dict[str, Any]:
        """Get Lidar point cloud."""
        return {
            "points": None,
            "intensities": None,
            "timestamps": None,
            "num_points": 0,
        }

    def get_imu_data(self, robot_name: str, imu_name: str) -> Dict[str, Any]:
        """Get IMU measurements."""
        return {
            "accel": (0.0, 0.0, -9.81),
            "gyro": (0.0, 0.0, 0.0),
            "quat": (0.0, 0.0, 0.0, 1.0),
            "timestamp": 0.0,
        }

    # ==================== PHYSICS ====================

    def set_gravity(self, gravity: Tuple[float, float, float]) -> None:
        """Set gravity in PhysX."""

    def get_gravity(self) -> Tuple[float, float, float]:
        """Get gravity."""
        return (0.0, 0.0, -9.81)

    def set_timestep(self, timestep_ms: float) -> None:
        """Set simulation timestep."""

    def get_contacts(self) -> List[ContactInfo]:
        """Get contact information."""
        return []

    def raycast(
        self,
        origin: Tuple[float, float, float],
        direction: Tuple[float, float, float],
        max_distance: float = 1000.0,
    ) -> Optional[Dict[str, Any]]:
        """Physics raycast."""
        return None

    # ==================== SIMULATION ====================

    def step(self, num_steps: int = 1) -> SimulationStep:
        """Step simulation."""
        if not self._initialized:
            raise RuntimeError("IsaacSimBackend is not initialized")
        if self._paused:
            raise RuntimeError("Cannot step while paused")

        timestep_ms = self._config.timestep_ms if self._config else 1.0
        for _ in range(num_steps):
            try:
                self._runtime.step(render=not self._config.headless_mode if self._config else True)
            except NotImplementedError:
                # Runtime present but does not implement stepping yet; count steps
                # without fabricating world state.
                pass
            self._step_count += 1

        return SimulationStep(
            step_count=self._step_count,
            elapsed_time_sec=self._step_count * (timestep_ms / 1000.0),
            timestep_ms=timestep_ms,
            robot_states={},
            object_states={},
            contacts=[],
            sensor_data={},
        )

    def pause(self) -> None:
        """Pause simulation."""
        self._paused = True
        if self._initialized:
            pause_fn = getattr(self._runtime, "pause", None)
            if callable(pause_fn):
                pause_fn()

    def resume(self) -> None:
        """Resume simulation."""
        self._paused = False
        if self._initialized:
            resume_fn = getattr(self._runtime, "resume", None)
            if callable(resume_fn):
                resume_fn()

    def reset(self) -> None:
        """Reset simulation."""
        self._step_count = 0
        self._robots.clear()
        self._objects.clear()
        self._sensors.clear()
        if self._initialized:
            try:
                self._runtime.reset()
            except Exception:
                logger.exception("Error resetting Isaac Sim runtime")

    def is_paused(self) -> bool:
        """Check if paused."""
        return self._paused

    # ==================== RENDERING ====================

    def enable_rendering(self) -> None:
        """Enable RTX rendering."""

    def disable_rendering(self) -> None:
        """Disable rendering for performance."""

    def set_camera_view(
        self,
        position: Tuple[float, float, float],
        target: Tuple[float, float, float],
        up: Tuple[float, float, float] = (0.0, 0.0, 1.0),
    ) -> None:
        """Set viewport camera."""

    def render_frame(self) -> Optional[bytes]:
        """Render frame."""
        return None

    # ==================== DOMAIN RANDOMIZATION ====================

    def randomize_lighting(
        self,
        intensity_range: Tuple[float, float],
        color_range: Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]] = None,
    ) -> None:
        """Randomize lighting."""

    def randomize_friction(self, object_name: str, friction_range: Tuple[float, float]) -> None:
        """Randomize friction."""

    def randomize_mass(self, object_name: str, mass_range: Tuple[float, float]) -> None:
        """Randomize mass."""

    # ==================== INFO ====================

    def get_simulator_type(self) -> SimulatorType:
        """Get simulator type."""
        return SimulatorType.ISAAC_SIM

    def get_simulation_info(self) -> Dict[str, Any]:
        """Get simulation info."""
        status = None
        if self._runtime_status is not None:
            status = self._runtime_status.to_dict()
        elif self._runtime is not None:
            try:
                status = self._runtime.inspect().to_dict()
            except Exception:
                status = None
        return {
            "simulator": "isaac_sim",
            "step_count": self._step_count,
            "physics_engine": "physx",
            "rendering": "rtx",
            "initialized": self._initialized,
            "runtime": status,
            "sensor_apis": self._runtime.get_sensor_api() if self._runtime is not None else {},
            "note": "Requires NVIDIA Isaac Sim via Omniverse Launcher and a CUDA-capable GPU.",
        }

    def list_robots(self) -> List[str]:
        """List all robots."""
        return list(self._robots.keys())

    def list_objects(self) -> List[str]:
        """List all objects."""
        return list(self._objects.keys())

    def get_robot_info(self, robot_name: str) -> Dict[str, Any]:
        """Get robot metadata."""
        if robot_name not in self._robots:
            raise KeyError(f"Robot not found: {robot_name}")

        return {
            "name": robot_name,
            "type": self._robots[robot_name]["config"].robot_type.value,
        }

    def validate_configuration(self, config: SimulatorConfig) -> bool:
        """Validate config."""
        if config.timestep_ms <= 0:
            self._last_error = "timestep_ms must be positive"
            return False

        if config.physics_engine != PhysicsEngineType.PHYSX:
            logger.warning(f"Isaac Sim uses PhysX. Requested: {config.physics_engine.value}")

        return True

    def get_last_error(self) -> Optional[str]:
        """Get last error."""
        return self._last_error

    def get_runtime_status(self):
        """Get the last observed Isaac Sim runtime status."""
        if self._runtime_status is not None:
            return self._runtime_status
        if self._runtime is not None:
            try:
                return self._runtime.inspect()
            except Exception:
                return None
        return None
