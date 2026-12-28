"""Core simulation engine with physics loop."""

import base64
import io
import math
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Optional

import numpy as np
from PIL import Image

from src.sensors.noise_models import AMBIENT_TEMP_C, ENTITY_TEMPS_C, ThermalEmissivityModel
from src.services.scene_geometry import (
    NO_BOXES,
    NOTHING,
    Boxes,
    RoutePlanner,
    View,
    boxes_from_obstacles,
    boxes_nearby,
    camera_view,
    cast_rays,
    clear_segments,
    close_pairs,
    containing_box,
    depth_image,
    grow,
    slide_along,
)

#: Height of an agent's LiDAR and cameras above its position (metres).
SENSOR_HEIGHT = 1.0

#: How far the RGB and thermal cameras see (metres).
_CAMERA_RANGE = 10_000.0

#: Shutter time of the RGB camera (seconds), which decides its motion blur.
_EXPOSURE = 1 / 60

#: Pictures averaged over an exposure.
_BLUR_SAMPLES = 5


@dataclass(frozen=True)
class Surface:
    """What something looks like to the RGB and thermal cameras."""

    rgb: tuple[int, int, int]
    temperature: float  # Celsius
    material: str  # a key of ThermalEmissivityModel.MATERIAL_EMISSIVITY


SKY = Surface((135, 180, 225), AMBIENT_TEMP_C, "sky")
GROUND_SURFACE = Surface((95, 95, 90), AMBIENT_TEMP_C, "asphalt")
WALL = Surface((170, 120, 95), ENTITY_TEMPS_C["obstacle"], "building")


@dataclass
class Vector3:
    """3D vector for physics calculations."""

    x: float
    y: float
    z: float

    def __add__(self, other: "Vector3") -> "Vector3":
        """Add vectors."""
        return Vector3(self.x + other.x, self.y + other.y, self.z + other.z)

    def __sub__(self, other: "Vector3") -> "Vector3":
        """Subtract vectors."""
        return Vector3(self.x - other.x, self.y - other.y, self.z - other.z)

    def __mul__(self, scalar: float) -> "Vector3":
        """Multiply by scalar."""
        return Vector3(self.x * scalar, self.y * scalar, self.z * scalar)

    def magnitude(self) -> float:
        """Calculate vector magnitude."""
        return math.sqrt(self.x**2 + self.y**2 + self.z**2)

    def normalize(self) -> "Vector3":
        """Normalize to unit vector."""
        mag = self.magnitude()
        if mag == 0:
            return Vector3(0, 0, 0)
        return Vector3(self.x / mag, self.y / mag, self.z / mag)

    def distance_to(self, other: "Vector3") -> float:
        """Calculate distance to another point."""
        return math.dist((self.x, self.y, self.z), (other.x, other.y, other.z))


@dataclass
class Agent:
    """Represents a single agent in simulation."""

    id: int
    position: Vector3
    velocity: Vector3
    acceleration: Vector3
    agent_type: str = "vehicle"
    max_velocity: float = 10.0
    collision_radius: float = 0.5
    goal: Optional[Vector3] = None
    reached_goal: bool = False
    state: str = "idle"  # idle, moving, goal_reached, collision

    def __post_init__(self):
        """Initialize agent after dataclass creation."""
        self._rgb_frame_count = 0
        self._lidar_frame_count = 0  # For reproducible per-frame lidar randomness
        self.trajectory: list[Any] = []  # List of (x, y) positions over time
        self._prev_reached_goal: bool = False  # Track previous goal state for edge detection
        self._prev_depth_map: Optional[np.ndarray[Any, Any]] = None  # For temporal filtering
        # What this agent's sensors can see; an engine points it at its world.
        # On its own, an agent stands on empty ground.
        self.surroundings: Callable[[], Boxes] = lambda: NO_BOXES
        # What those boxes look like, in the same order; walls if it runs out.
        self.appearances: Callable[[], list[Surface]] = lambda: []
        self._heading = 0.0  # camera direction, kept while standing still
        self._route: list[Any] = []  # turning points still ahead, then the goal
        self._touching: set[int] = set()  # obstacles touched in the last step
        self.seed_noise(0)

    def seed_noise(self, seed: int) -> None:
        """Make this agent's sensor noise repeatable, and its own.

        It does not come from numpy's global state, which anything else in the
        process could advance or reseed.
        """
        self._noise = np.random.default_rng((seed, self.id))
        # How far off this agent's thermal camera is, in calibration errors.
        self._thermal_bias = float(np.random.default_rng((seed, self.id, 7919)).normal())

    def sensor_origin(self) -> np.ndarray[Any, Any]:
        """Where the agent's LiDAR and cameras are."""
        return np.array([self.position.x, self.position.y, self.position.z + SENSOR_HEIGHT])

    def heading(self) -> float:
        """Direction of travel (radians from +x); the last one while standing."""
        if math.hypot(self.velocity.x, self.velocity.y) > 1e-6:
            self._heading = math.atan2(self.velocity.y, self.velocity.x)
        return self._heading

    def generate_lidar_cloud(
        self,
        rain_intensity: float = 0.0,
        beam_spread: float = 0.1,
        multipath_probability: float = 0.05,
        add_temporal_jitter: bool = True,
    ) -> list[Any]:
        """Scan the surroundings: obstacles, other agents and the ground.

        Points are relative to the sensor, `SENSOR_HEIGHT` above the agent, in
        world axes. A beam that meets nothing gives a point at maximum range.

        Args:
            rain_intensity: Rain intensity (0-1, where 1 = 80% point loss)
            beam_spread: Beam spread angle in degrees (angular resolution)
            multipath_probability: Probability of multi-path returns per ray
            add_temporal_jitter: Add temporal noise (frame-to-frame jitter)

        Returns:
            List of [x, y, z] points with realistic artifacts
        """
        # 512 rays × 16 layers = 8192 points
        num_rays = 512
        num_layers = 16
        max_range = 300  # meters

        # Use a local, deterministically-seeded RNG instead of the global
        # numpy random state. Seeding from the agent's position and an
        # internal frame counter means two agents at the same location
        # produce identical clouds for the same frame (reproducible), while
        # successive frames of one agent still vary (temporal realism).
        # The global np.random made output depend on call order, so clouds
        # were irreproducible even when every stochastic effect was off.
        seed = (
            int(round(self.position.x * 1000)),
            int(round(self.position.y * 1000)),
            int(round(self.position.z * 1000)),
            self._lidar_frame_count,
        )
        rng = np.random.default_rng(seed)
        self._lidar_frame_count += 1

        vertical = np.repeat(-15 + np.arange(num_layers) / num_layers * 30, num_rays)
        horizontal = np.tile(np.arange(num_rays) / num_rays * 360, num_layers)

        # Rain loses beams: at intensity 1.0, about 80% of them.
        if rain_intensity > 0:
            kept = rng.random(len(vertical)) >= rain_intensity * 0.8
            vertical, horizontal = vertical[kept], horizontal[kept]
        if beam_spread > 0:
            horizontal = horizontal + rng.normal(0, beam_spread, len(horizontal))

        def directions(
            vert_deg: np.ndarray[Any, Any], horz_deg: np.ndarray[Any, Any]
        ) -> np.ndarray[Any, Any]:
            vert, horz = np.radians(vert_deg), np.radians(horz_deg)
            flat = np.cos(vert)
            return np.column_stack([flat * np.cos(horz), flat * np.sin(horz), np.sin(vert)])

        beams = directions(vertical, horizontal)
        distance = cast_rays(self.surroundings(), self.sensor_origin(), beams, max_range)
        if add_temporal_jitter:  # 1% range noise, different every frame
            distance = distance + rng.normal(0, 0.01 * distance)
        points = beams * distance[:, None]

        # Multi-path: a false echo from a ground bounce, slightly off-angle.
        if multipath_probability > 0:
            echo = rng.random(len(points)) < multipath_probability
            bounced = directions(-vertical[echo], horizontal[echo] + rng.normal(0, 2, echo.sum()))
            points = np.vstack([points, bounced * (distance[echo] * 0.8)[:, None]])

        return list(points.tolist())

    def generate_depth_map(
        self,
        min_range: float = 0.1,
        max_range: float = 300.0,
        quantization: float = 0.001,
        temporal_filter: bool = True,
    ) -> str:
        """Depth image of the surroundings with sensor effects (float32, base64).

        A level camera with a 90-degree field of view looks along the agent's
        heading, `SENSOR_HEIGHT` above it. Values are metres along the viewing
        axis; `max_range` where there is nothing.

        Args:
            min_range: Minimum detectable range (meters, default 0.1m)
            max_range: Maximum detectable range (meters, default 300m)
            quantization: Depth quantization step (meters, default 0.001m = 1mm)
            temporal_filter: Apply temporal filtering (frame averaging)

        Returns:
            Base64-encoded depth map (512x512 float32 array)
        """
        depth_map = depth_image(
            self.surroundings(), self.sensor_origin(), self.heading(), 512, max_range
        )

        # Apply depth sensor effects
        depth_map = self._apply_depth_sensor_effects(
            depth_map,
            min_range=min_range,
            max_range=max_range,
            quantization=quantization,
            temporal_filter=temporal_filter,
        )

        # Encode as base64
        depth_bytes = depth_map.astype(np.float32).tobytes()
        base64_str = base64.b64encode(depth_bytes).decode("utf-8")
        return base64_str

    def _apply_depth_sensor_effects(
        self,
        depth_map: np.ndarray[Any, Any],
        min_range: float = 0.1,
        max_range: float = 300.0,
        quantization: float = 0.001,
        temporal_filter: bool = True,
    ) -> np.ndarray[Any, Any]:
        """Apply realistic depth camera sensor effects.

        Args:
            depth_map: Input depth map (H×W float32)
            min_range: Near clip plane (meters)
            max_range: Far clip plane (meters)
            quantization: Quantization step (meters)
            temporal_filter: Use frame averaging for smoothing

        Returns:
            Depth map with applied sensor effects (float32)
        """
        from services.sensor_effects import quantize

        result: np.ndarray[Any, Any] = depth_map.astype(np.float32)

        # 1. Near/far clip plane enforcement
        result = np.clip(result, min_range, max_range)

        # 2. Range-based Gaussian noise (higher at far ranges)
        # Noise increases with distance (1% of range), vectorized
        noise_sigma = result * 0.01
        noise = self._noise.normal(0, 1, result.shape).astype(np.float32)
        result = result + noise * noise_sigma

        # 3. Clip to valid range after noise
        result = np.clip(result, min_range, max_range)

        # 4. Edge artifact simulation (higher uncertainty at depth discontinuities)
        # Vectorized edge detection using numpy gradient
        gradient_y, gradient_x = np.gradient(result)
        gradient_mag = np.sqrt(gradient_x**2 + gradient_y**2)

        # Add extra noise at edges (threshold: 10% of max_range)
        edge_threshold = max_range * 0.1
        edge_mask = gradient_mag > edge_threshold

        if np.any(edge_mask):
            edge_noise = self._noise.normal(0, max_range * 0.02, result.shape)
            result[edge_mask] = np.clip(
                result[edge_mask] + edge_noise[edge_mask], min_range, max_range
            )

        # 5. Quantization (1mm steps default), last so that every pixel is a
        # whole number of steps; rounding up must not leave the range
        if quantization > 0:
            result = np.clip(quantize(result, quantization), min_range, max_range)

        # 6. Temporal filtering (frame averaging with previous frame)
        if temporal_filter and self._prev_depth_map is not None:
            # Simple exponential moving average (alpha=0.3)
            alpha = 0.3
            result = alpha * result + (1 - alpha) * self._prev_depth_map

        # Store for next frame's temporal filtering
        self._prev_depth_map = result.copy()

        return result

    def _look(
        self,
        width: int,
        height: int,
        fov: float = 90.0,
        fov_vertical: Optional[float] = None,
        ahead: float = 0.0,
    ) -> tuple[View, list[Surface]]:
        """The camera's view, and the surface for each `View.surface` + 2.

        `ahead` moves the camera that many metres forward.
        """
        boxes = self.surroundings()
        heading = self.heading()
        forward = np.array([math.cos(heading), math.sin(heading), 0.0])
        view = camera_view(
            boxes,
            self.sensor_origin() + ahead * forward,
            heading,
            width,
            height,
            _CAMERA_RANGE,
            fov,
            fov_vertical,
        )
        known = self.appearances()[: len(boxes[0])]
        return view, [SKY, GROUND_SURFACE, *known, *[WALL] * (len(boxes[0]) - len(known))]

    def surface(self) -> Surface:
        """What this agent looks like to others: its state gives its colour."""
        kind = {"pedestrian": "human", "person": "human"}.get(self.agent_type, self.agent_type)
        material = {"human": "person", "vehicle": "car"}.get(kind, "default")
        temperature = ENTITY_TEMPS_C.get(kind, AMBIENT_TEMP_C)
        return Surface(self._get_color_by_state(), temperature, material)

    def picture(
        self,
        width: int,
        height: int,
        fov: float = 90.0,
        fov_vertical: Optional[float] = None,
        exposure: float = 0.0,
    ) -> np.ndarray[Any, Any]:
        """What the RGB camera looks at (H×W×3 float32, 0-255), without sensor effects.

        While the shutter is open for `exposure` seconds the camera moves with
        the agent, which blurs what is near. The motion of others is left out.
        """
        travel = math.hypot(self.velocity.x, self.velocity.y) * exposure
        moments = np.linspace(0, travel, _BLUR_SAMPLES).tolist() if travel > 0 else [0.0]
        total = np.zeros((height, width, 3), dtype=np.float32)
        for ahead in moments:
            view, surfaces = self._look(width, height, fov, fov_vertical, ahead)
            colors = np.array([s.rgb for s in surfaces], dtype=np.float32)
            light = np.where(view.surface == NOTHING, 1.0, 0.4 + 0.6 * view.light)
            total += colors[view.surface - NOTHING] * light[..., None].astype(np.float32)
        return np.asarray(total / len(moments))

    def temperatures(
        self, width: int, height: int, fov: float = 90.0, fov_vertical: Optional[float] = None
    ) -> np.ndarray[Any, Any]:
        """Apparent temperatures the thermal camera looks at (H×W, Celsius), exact."""
        view, surfaces = self._look(width, height, fov, fov_vertical)
        model = ThermalEmissivityModel(AMBIENT_TEMP_C)
        apparent = [
            model.apparent_temperature(s.temperature, s.material, AMBIENT_TEMP_C) for s in surfaces
        ]
        return np.asarray(np.array(apparent)[view.surface - NOTHING])

    def generate_rgb_frame(self, iso: int = 100, color_grading: str = "daylight") -> str:
        """Picture of the surroundings with sensor effects (JPEG, base64).

        The camera is where the depth camera is and looks the same way, 90
        degrees wide. Obstacles, other agents (as boxes, coloured by their
        state) and the ground are plain surfaces lit by the sun; there are no
        textures or shadows.

        Args:
            iso: ISO sensitivity (100, 400, 1600, 3200) - higher = more noise
            color_grading: Preset ("daylight", "night", "thermal_tint", "none")

        Returns:
            Base64-encoded JPEG image (640x480) with sensor artifacts
        """
        img_array = self.picture(640, 480, exposure=_EXPOSURE)

        # Apply sensor effects
        img_array = self._apply_sensor_effects(img_array, iso=iso, color_grading=color_grading)

        # Convert to JPEG
        img = Image.fromarray(img_array, "RGB")
        buffer = io.BytesIO()
        img.save(buffer, format="JPEG", quality=85)
        jpeg_bytes = buffer.getvalue()

        # Encode to base64
        base64_str = base64.b64encode(jpeg_bytes).decode("utf-8")
        self._rgb_frame_count += 1
        return base64_str

    def _apply_sensor_effects(
        self,
        img_array: np.ndarray[Any, Any],
        iso: int = 100,
        color_grading: str = "daylight",
    ) -> np.ndarray[Any, Any]:
        """Apply realistic RGB camera sensor effects, in the order light meets them.

        Args:
            img_array: Input RGB image (H×W×3, 0-255)
            iso: ISO sensitivity (100-3200)
            color_grading: Preset ("daylight", "night", "thermal_tint", "none")

        Returns:
            Image with applied effects (uint8)
        """
        from services.sensor_effects import (
            add_gaussian_noise,
            apply_color_grading,
            apply_radial_distortion,
        )

        result = img_array.astype(np.float32)

        # 1. Lens distortion (slight barrel distortion)
        result = apply_radial_distortion(result, k1=0.05, k2=0.01)

        # 2. ISO-based Gaussian noise (higher ISO = more noise)
        iso_noise_map = {100: 3.0, 400: 8.0, 1600: 20.0, 3200: 45.0}
        noise_sigma = iso_noise_map.get(iso, 3.0)
        result = add_gaussian_noise(result, noise_sigma, 0, 255, rng=self._noise)

        # 3. Color grading preset
        result = apply_color_grading(result.astype(np.uint8), color_grading)

        return result.astype(np.uint8)

    def generate_thermal_image(
        self, min_temp: float = -20.0, max_temp: float = 60.0, calibration_error: float = 2.0
    ) -> str:
        """Apparent temperature of the surroundings (float32, Celsius, base64).

        Same camera position and direction as `generate_rgb_frame`. Each
        surface has one temperature, seen through its material's emissivity;
        the sky and the ground are at ambient temperature.

        Args:
            min_temp: Minimum temperature range (Celsius, default -20°C)
            max_temp: Maximum temperature range (Celsius, default +60°C)
            calibration_error: Typical offset of a camera (degrees). Each
                agent's camera is off by its own fixed amount.

        Returns:
            Base64-encoded thermal image (256x256 float32 array)
        """
        thermal_map = self.temperatures(256, 256)
        thermal_map = thermal_map + self._thermal_bias * calibration_error
        thermal_map = thermal_map + self._noise.normal(0, 0.2, thermal_map.shape)
        thermal_map = np.clip(thermal_map, min_temp, max_temp)

        # Encode as base64
        thermal_bytes = thermal_map.astype(np.float32).tobytes()
        base64_str = base64.b64encode(thermal_bytes).decode("utf-8")
        return base64_str

    def _get_color_by_state(self) -> tuple[int, int, int]:
        """Get RGB color based on agent state."""
        if self.state == "moving":
            return (0, 255, 0)  # Green
        elif self.state == "goal_reached":
            return (255, 255, 0)  # Yellow
        elif self.state == "collision":
            return (255, 0, 0)  # Red
        else:
            return (0, 150, 255)  # Blue (idle)

    def update_physics(self, dt: float) -> None:
        """Update agent physics using (explicit/forward) Euler integration.

        Args:
            dt: Timestep in seconds
        """
        # Explicit Euler integrates position from the velocity at the start
        # of the step, not the velocity after this step's acceleration has
        # already been applied to it -- using the post-update velocity here
        # made this semi-implicit (symplectic) Euler instead, which is a
        # different (also valid, but not what this method documents or what
        # callers doing their own manual integration checks assume) scheme.
        old_velocity = self.velocity

        # v = v + a*dt
        self.velocity = self.velocity + self.acceleration * dt

        # Clamp velocity to max
        vel_mag = self.velocity.magnitude()
        if vel_mag > self.max_velocity:
            self.velocity = self.velocity.normalize() * self.max_velocity

        # x = x + v*dt (using the pre-update velocity)
        self.position = self.position + old_velocity * dt

        # Reset acceleration (forces applied each frame)
        self.acceleration = Vector3(0, 0, 0)

    def apply_force(self, force: Vector3) -> None:
        """Apply force to agent (simplified: F = ma, a = F/1.0 for m=1)."""
        self.acceleration = self.acceleration + force

    def distance_to_agent(self, other: "Agent") -> float:
        """Calculate distance to another agent."""
        return self.position.distance_to(other.position)

    def check_collision(self, other: "Agent") -> bool:
        """Check if this agent collides with another."""
        min_distance = self.collision_radius + other.collision_radius
        actual_distance = self.distance_to_agent(other)
        return actual_distance < min_distance

    def move_towards_goal(self, force_magnitude: float = 1.0) -> None:
        """Apply force towards goal if set."""
        if self.goal is None or self.reached_goal:
            return

        direction = self.goal - self.position
        distance = direction.magnitude()

        if distance < 1.0:  # Goal reached threshold
            self.reached_goal = True
            self.velocity = Vector3(0, 0, 0)
            return

        direction = direction.normalize()
        force = direction * force_magnitude
        self.apply_force(force)

    def clamp_position(
        self,
        x_min: float,
        x_max: float,
        y_min: float,
        y_max: float,
        min_bounce_speed: float = 0.5,
    ) -> None:
        """Clamp agent position to world bounds."""
        self.position.x = max(x_min, min(x_max, self.position.x))
        self.position.y = max(y_min, min(y_max, self.position.y))
        # Bounce off boundaries. `velocity *= -0.5` only reverses/damps
        # existing motion -- an agent found at/past a boundary with zero (or
        # already-outward) velocity component would otherwise never actually
        # move back inside on the next step, since 0 * -0.5 stays 0. Give it
        # a minimum inward nudge in that case.
        if self.position.x <= x_min or self.position.x >= x_max:
            inward = 1.0 if self.position.x <= x_min else -1.0
            self.velocity.x = (
                self.velocity.x * -0.5 if self.velocity.x != 0 else inward * min_bounce_speed
            )
        if self.position.y <= y_min or self.position.y >= y_max:
            inward = 1.0 if self.position.y <= y_min else -1.0
            self.velocity.y = (
                self.velocity.y * -0.5 if self.velocity.y != 0 else inward * min_bounce_speed
            )


class Event:
    """Simulation event."""

    def __init__(
        self,
        timestamp: float,
        event_type: str,
        agent_ids: Optional[list[int]] = None,
        data: Optional[dict[str, Any]] = None,
    ):
        """Initialize event."""
        self.id: Optional[int] = None  # assigned by SimulationEngine._next_event_id
        self.timestamp = timestamp
        self.event_type = event_type
        self.agent_ids = agent_ids or []
        self.data = data or {}


class SimulationEngine:
    """Main simulation engine with physics loop."""

    def __init__(
        self,
        num_agents: int,
        duration: float,
        timestep: float = 0.016,
        world_bounds: tuple[float, float, float, float] = (0, 1000, 0, 1000),
        num_obstacles: int = 10,
        seed: int = 42,
    ):
        """Initialize simulation.

        Args:
            num_agents: Number of agents to spawn
            duration: Total simulation duration (seconds)
            timestep: Physics timestep (seconds)
            world_bounds: (x_min, x_max, y_min, y_max)
            num_obstacles: Number of obstacles to generate
            seed: Same seed, same world, same sensor noise
        """
        if seed < 0:
            raise ValueError("seed must not be negative")
        self.seed = seed
        self.num_agents = num_agents
        self.duration = duration
        self.timestep = timestep
        self.x_min, self.x_max, self.y_min, self.y_max = world_bounds
        self.num_obstacles = num_obstacles
        self.reset()

    def reset(self, seed: Optional[int] = None) -> None:
        """Back to the start: the same world again, or the one of another seed."""
        if seed is not None:
            if seed < 0:
                raise ValueError("seed must not be negative")
            self.seed = seed
        self.current_time = 0.0
        self.step_count = 0
        self.agents: dict[int, Agent] = {}
        self.events: list[Event] = []
        self.obstacles: list[Any] = []
        self._next_event_id: int = 0  # Monotonic event ID counter

        # Statistics
        self.total_collisions = 0
        self.goals_reached = 0
        self.is_running: bool = True

        self._spawn_agents()
        self._spawn_obstacles()
        self._planners: dict[float, RoutePlanner] = {}  # by agent radius
        self._clear_spawn_points()
        for agent in self.agents.values():
            agent.surroundings = partial(self._visible_to, agent)
            agent.appearances = partial(self._appearances_to, agent)

    def _spawn_agents(self) -> None:
        """Spawn agents randomly in world."""
        # The older generator, so that seed 42 is the world this always made.
        rng = np.random.RandomState(self.seed)

        for i in range(self.num_agents):
            x = rng.uniform(self.x_min, self.x_max)
            y = rng.uniform(self.y_min, self.y_max)

            agent = Agent(
                id=i,
                position=Vector3(x, y, 0),
                velocity=Vector3(0, 0, 0),
                acceleration=Vector3(0, 0, 0),
            )

            # Assign random goal
            goal_x = rng.uniform(self.x_min, self.x_max)
            goal_y = rng.uniform(self.y_min, self.y_max)
            agent.goal = Vector3(goal_x, goal_y, 0)
            agent.seed_noise(self.seed)

            self.agents[i] = agent

    def _spawn_obstacles(self) -> None:
        """Generate obstacles in world."""
        rng = np.random.RandomState(self.seed)

        for i in range(self.num_obstacles):
            x = rng.uniform(self.x_min + 50, self.x_max - 50)
            y = rng.uniform(self.y_min + 50, self.y_max - 50)

            width = rng.uniform(20, 80)
            height = rng.uniform(20, 80)

            obstacle = {
                "id": i,
                "position": {"x": x, "y": y, "z": 0},
                "size": {"x": width, "y": height, "z": 5},
                "type": "wall",
            }
            self.obstacles.append(obstacle)

    def _clear_spawn_points(self) -> None:
        """Move agents and goals that landed inside an obstacle out of it."""
        walls = boxes_from_obstacles(self.obstacles)
        rng = np.random.RandomState(self.seed)
        for agent in self.agents.values():
            solid = grow(walls, agent.collision_radius)
            for point in (agent.position, agent.goal):
                tries = 0
                while point is not None and containing_box(solid, point.x, point.y) is not None:
                    if tries == 1000:
                        raise ValueError(
                            "the obstacles leave no room for agents; use a larger world "
                            "or fewer obstacles"
                        )
                    point.x = rng.uniform(self.x_min, self.x_max)
                    point.y = rng.uniform(self.y_min, self.y_max)
                    tries += 1

    def _visible_to(self, agent: Agent) -> Boxes:
        """Everything solid that an agent's sensors can see."""
        lo, hi = boxes_from_obstacles(self.obstacles)
        others = [a for a in self.agents.values() if a is not agent]
        if not others:
            return lo, hi
        centre = np.array([[a.position.x, a.position.y, a.position.z] for a in others])
        radius = np.array([[a.collision_radius] for a in others])
        # An agent stands on its position: twice its radius tall and wide.
        base = centre - radius * [1, 1, 0]
        return np.vstack([lo, base]), np.vstack([hi, base + 2 * radius])

    def _appearances_to(self, agent: Agent) -> list[Surface]:
        """What the boxes of `_visible_to` look like, in the same order."""
        others = [a.surface() for a in self.agents.values() if a is not agent]
        return [WALL] * len(self.obstacles) + others

    def _planner(self, radius: float, walls: Boxes) -> RoutePlanner:
        planner = self._planners.get(radius)
        if planner is None or not np.array_equal(planner.walls, walls):
            bounds = (self.x_min, self.x_max, self.y_min, self.y_max)
            planner = self._planners[radius] = RoutePlanner(walls, bounds)
        return planner

    def _steer(self, agent: Agent, walls: Boxes, way_is_free: bool, force: float) -> None:
        """Accelerate toward the goal, going around whatever is in the way.

        Args:
            way_is_free: Whether the agent's next point is in plain sight.
        """
        if agent.goal is None or agent.reached_goal or (way_is_free and not agent._route):
            agent.move_towards_goal(force)
            return
        here, goal = (agent.position.x, agent.position.y), (agent.goal.x, agent.goal.y)
        if not way_is_free or agent._route[-1] != goal:
            # No way there at all: head for the goal and stop at the wall.
            route = self._planner(agent.collision_radius, walls).route(here, goal)
            agent._route = route or [goal]
        elif len(agent._route) > 1 and math.dist(here, agent._route[0]) < 1.0:
            agent._route.pop(0)

        if agent.position.distance_to(agent.goal) < 1.0:
            agent.move_towards_goal(force)  # arrives
            return
        # Slow down in time for the next turn instead of overshooting it.
        x, y = agent._route[0]
        way = Vector3(x, y, agent.goal.z) - agent.position
        speed = min(agent.max_velocity, math.sqrt(force * way.magnitude()))
        change = way.normalize() * speed - agent.velocity
        wanted = change * (1.0 / self.timestep)
        if wanted.magnitude() > force:
            wanted = wanted.normalize() * force
        agent.apply_force(wanted)

    def _move(self, agents: list[Agent], walls: Boxes, step_events: list[Event]) -> None:
        """Steer and advance agents of one size, whose limits are ``walls``."""
        old = np.array([[a.position.x, a.position.y] for a in agents])
        ahead = [a._route[0] if a._route else (a.goal.x, a.goal.y) if a.goal else p
                 for a, p in zip(agents, old)]  # fmt: skip
        free = clear_segments(walls, old, np.array(ahead, dtype=float))
        for agent, way_is_free in zip(agents, free):
            self._steer(agent, walls, bool(way_is_free), force=2.0)
            agent.update_physics(self.timestep)
            agent.clamp_position(self.x_min, self.x_max, self.y_min, self.y_max)

        new = np.array([[a.position.x, a.position.y] for a in agents])
        for index, near in enumerate(boxes_nearby(walls, old, new)):
            agent = agents[index]
            if not near:
                agent._touching.clear()
                continue
            for hit in self._stop_at_walls(agent, walls, (old[index, 0], old[index, 1])):
                self.total_collisions += 1
                self._record(
                    step_events,
                    "collision",
                    [agent.id],
                    {
                        "position": {"x": agent.position.x, "y": agent.position.y},
                        "obstacle_id": self.obstacles[hit]["id"],
                    },
                )

    def _stop_at_walls(self, agent: Agent, walls: Boxes, old: tuple[float, float]) -> list[int]:
        """Keep a step from ending in, or passing through, an obstacle.

        The agent slides along the wall. Returns the obstacles newly touched.
        """
        x, hit_x = slide_along(walls, 0, old[0], agent.position.x, old[1])
        y, hit_y = slide_along(walls, 1, old[1], agent.position.y, x)
        agent.position.x, agent.position.y = float(x), float(y)
        if hit_x is not None:
            agent.velocity.x = 0.0
        if hit_y is not None:
            agent.velocity.y = 0.0
        touching = {hit for hit in (hit_x, hit_y) if hit is not None}
        new = sorted(touching - agent._touching)
        agent._touching = touching
        return new

    def _record(
        self, events: list[Event], event_type: str, agents: list[Any], data: dict[str, Any]
    ) -> None:
        event = Event(self.current_time, event_type, agents, data)
        event.id = self._next_event_id
        self._next_event_id += 1
        events.append(event)

    def _update_agent_states(self) -> None:
        """Update agent states based on motion and status."""
        for agent in self.agents.values():
            if agent.reached_goal:
                agent.state = "goal_reached"
            elif agent.velocity.magnitude() > 0.1:
                agent.state = "moving"
            else:
                agent.state = "idle"

            agent.trajectory.append((agent.position.x, agent.position.y))

    def step(self) -> list[Event]:
        """Execute one simulation step.

        Returns:
            List of events that occurred this step
        """
        step_events: list[Event] = []

        # 0. Update agent states
        self._update_agent_states()

        # 1. Update agent physics
        agent_list = list(self.agents.values())
        obstacles = boxes_from_obstacles(self.obstacles)
        for radius in dict.fromkeys(agent.collision_radius for agent in agent_list):
            group = [agent for agent in agent_list if agent.collision_radius == radius]
            self._move(group, grow(obstacles, radius), step_events)

        # 2. Collision detection
        positions = np.array([[a.position.x, a.position.y] for a in agent_list]).reshape(-1, 2)
        reach = 2 * max((a.collision_radius for a in agent_list), default=0.0)
        for i, j in close_pairs(positions, reach):
            agent_a, agent_b = agent_list[i], agent_list[j]
            if agent_a.check_collision(agent_b):
                # Record collision
                self.total_collisions += 1
                event = Event(
                    timestamp=self.current_time,
                    event_type="collision",
                    agent_ids=[agent_a.id, agent_b.id],
                    data={
                        "position": {
                            "x": agent_a.position.x,
                            "y": agent_a.position.y,
                        }
                    },
                )
                event.id = self._next_event_id
                self._next_event_id += 1
                step_events.append(event)

                # Bounce agents apart
                diff = agent_a.position - agent_b.position
                diff = diff.normalize() * 0.5
                agent_a.velocity = agent_a.velocity + diff
                agent_b.velocity = agent_b.velocity - diff

        # 3. Goal reached detection
        for agent in self.agents.values():
            if agent.reached_goal and not agent._prev_reached_goal:
                self.goals_reached += 1
                event = Event(
                    timestamp=self.current_time,
                    event_type="goal_reached",
                    agent_ids=[agent.id],
                )
                event.id = self._next_event_id
                self._next_event_id += 1
                step_events.append(event)
            agent._prev_reached_goal = agent.reached_goal

        # 4. Emit step complete event
        step_event = Event(
            timestamp=self.current_time,
            event_type="step_complete",
            data={"step": self.step_count, "agents": len(self.agents)},
        )
        step_event.id = self._next_event_id
        self._next_event_id += 1
        step_events.append(step_event)

        # Update time
        self.current_time += self.timestep
        self.step_count += 1

        # Store events
        self.events.extend(step_events)

        return step_events

    def run(self) -> None:
        """Run entire simulation to completion."""
        max_steps = int(self.duration / self.timestep)

        for _ in range(max_steps):
            if self.current_time >= self.duration:
                break
            self.step()

    def get_agent_state(self, agent_id: int) -> dict[str, Any]:
        """Get current state of an agent."""
        if agent_id not in self.agents:
            return {}

        agent = self.agents[agent_id]
        return {
            "id": agent.id,
            "position": {
                "x": agent.position.x,
                "y": agent.position.y,
                "z": agent.position.z,
            },
            "velocity": {
                "x": agent.velocity.x,
                "y": agent.velocity.y,
                "z": agent.velocity.z,
            },
        }

    def get_summary(self) -> dict[str, Any]:
        """Get simulation summary statistics."""
        return {
            "total_steps": self.step_count,
            "current_time": self.current_time,
            "total_events": len(self.events),
            "total_collisions": self.total_collisions,
            "goals_reached": self.goals_reached,
            "agents": len(self.agents),
        }

    def get_agent_rgb_frame(self, agent_id: int) -> Optional[str]:
        """Get RGB frame (JPEG base64) from agent.

        Args:
            agent_id: Agent ID

        Returns:
            Base64-encoded JPEG string or None if agent not found
        """
        if agent_id not in self.agents:
            return None
        agent = self.agents[agent_id]
        return agent.generate_rgb_frame()

    def get_all_agents_rgb_frames(self) -> dict[int, str]:
        """Get RGB frames for all agents.

        Returns:
            Dictionary mapping agent_id to base64-encoded JPEG
        """
        frames = {}
        for agent_id, agent in self.agents.items():
            frames[agent_id] = agent.generate_rgb_frame()
        return frames

    def get_agent_depth_map(self, agent_id: int) -> Optional[str]:
        """Get depth map (base64 encoded) from agent.

        Args:
            agent_id: Agent ID

        Returns:
            Base64-encoded depth map or None if agent not found
        """
        if agent_id not in self.agents:
            return None
        agent = self.agents[agent_id]
        return agent.generate_depth_map()

    def get_all_agents_depth_maps(self) -> dict[int, str]:
        """Get depth maps for all agents.

        Returns:
            Dictionary mapping agent_id to base64-encoded depth map
        """
        maps = {}
        for agent_id, agent in self.agents.items():
            maps[agent_id] = agent.generate_depth_map()
        return maps

    def get_agent_lidar_cloud(self, agent_id: int) -> Optional[list[Any]]:
        """Get lidar point cloud from agent.

        Args:
            agent_id: Agent ID

        Returns:
            List of [x, y, z] points or None if agent not found
        """
        if agent_id not in self.agents:
            return None
        agent = self.agents[agent_id]
        return agent.generate_lidar_cloud()

    def get_all_agents_lidar_clouds(self) -> dict[int, list[Any]]:
        """Get lidar point clouds for all agents.

        Returns:
            Dictionary mapping agent_id to point cloud (list of [x, y, z])
        """
        clouds = {}
        for agent_id, agent in self.agents.items():
            clouds[agent_id] = agent.generate_lidar_cloud()
        return clouds

    def get_agent_thermal_image(self, agent_id: int) -> Optional[str]:
        """Get thermal image (base64 encoded) from agent.

        Args:
            agent_id: Agent ID

        Returns:
            Base64-encoded thermal image or None if agent not found
        """
        if agent_id not in self.agents:
            return None
        agent = self.agents[agent_id]
        return agent.generate_thermal_image()

    def get_all_agents_thermal_images(self) -> dict[int, str]:
        """Get thermal images for all agents.

        Returns:
            Dictionary mapping agent_id to base64-encoded thermal image
        """
        images = {}
        for agent_id, agent in self.agents.items():
            images[agent_id] = agent.generate_thermal_image()
        return images

    def get_obstacles(self) -> list[Any]:
        """Get all obstacles in world.

        Returns:
            List of obstacle dictionaries
        """
        return self.obstacles

    def get_agent_trajectory(self, agent_id: int, max_points: int = 500) -> list[Any]:
        """Get trajectory for an agent (limited to max_points most recent).

        Args:
            agent_id: Agent ID
            max_points: Maximum trajectory points to return

        Returns:
            List of [x, y] positions or empty list if agent not found
        """
        if agent_id not in self.agents:
            return []
        agent = self.agents[agent_id]
        return agent.trajectory[-max_points:] if agent.trajectory else []

    def get_all_agent_trajectories(self, max_points: int = 500) -> dict[int, list[Any]]:
        """Get trajectories for all agents.

        Args:
            max_points: Maximum trajectory points per agent

        Returns:
            Dictionary mapping agent_id to trajectory (list of [x, y])
        """
        trajectories = {}
        for agent_id, agent in self.agents.items():
            trajectories[agent_id] = agent.trajectory[-max_points:] if agent.trajectory else []
        return trajectories
