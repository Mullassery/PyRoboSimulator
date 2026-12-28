"""MuJoCo Backend Implementation - Real physics via the `mujoco` package.

This is a genuine physics integration: it builds an actual MuJoCo model
(`mujoco.MjSpec` -> `mujoco.MjModel`/`mujoco.MjData`), steps real dynamics
with `mujoco.mj_step`, and extracts real state (body positions/velocities,
joint positions/velocities, contact forces) from the physics engine — no
hand-computed or hardcoded results.

Model loading: `RobotConfig.model_path` / object `model_path` may point to
a real MJCF (`.xml`) or URDF (`.urdf`) file, which MuJoCo's own compiler
parses natively via `mujoco.MjSpec.from_file`. As a convenience for
programmatic spawning without an asset file, a `"primitive:<shape>"`
path (e.g. `"primitive:box:0.1,0.1,0.1"`) synthesizes a simple rigid body
with a real inertial mass and a free joint. Any other path that does not
exist on disk raises `FileNotFoundError` rather than silently
substituting fake data.

Multi-body composition uses MuJoCo's `MjSpec.attach()` API (MuJoCo >= 3.0)
to graft each spawned robot/object's spec into a shared world spec at a
requested pose, then recompiles a single `MjModel`/`MjData` so all bodies
interact through one real contact solver. Existing bodies' simulation
state (qpos/qvel) is snapshotted and restored across recompiles so that
spawning a new object mid-simulation does not reset physics already in
progress.

Requires the optional `mujoco` dependency (`pip install mujoco`, or
`pip install -e ".[physics]"` in this package). Import is deferred into
`__init__` so importing this module without MuJoCo installed doesn't
crash the rest of the `backend.src.simulators` package; attempting to use
the backend without MuJoCo installed raises a clear `ImportError`.
"""

import logging
import math
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from src.sensors.noise_models import AMBIENT_TEMP_C, ENTITY_TEMPS_C, ThermalEmissivityModel
from src.simulators.backend_interface import (
    ContactInfo,
    ObjectState,
    RobotConfig,
    RobotState,
    SensorConfig,
    SensorData,
    SensorType,
    SimulationStep,
    SimulatorBackend,
    SimulatorConfig,
    SimulatorType,
    WorldConfig,
)
from src.simulators.rng import DEFAULT_SEED, make_rng

logger = logging.getLogger(__name__)

_M_PER_DEG_LAT = 111320.0

try:
    import mujoco

    MUJOCO_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only when mujoco is absent
    mujoco = None  # type: ignore[assignment]
    MUJOCO_AVAILABLE = False


# ==================== QUATERNION CONVENTION HELPERS ====================
# The PyRoboSimulator interface uses (x, y, z, w) quaternions (ROS/graphics
# convention). MuJoCo uses (w, x, y, z) everywhere in MJCF and MjModel/MjData.


def _xyzw_to_wxyz(q: Tuple[float, float, float, float]) -> List[float]:
    x, y, z, w = q
    return [w, x, y, z]


def _wxyz_to_xyzw(q: np.ndarray[Any, Any]) -> Tuple[float, float, float, float]:
    w, x, y, z = q
    return (float(x), float(y), float(z), float(w))


@dataclass
class _RobotEntry:
    config: RobotConfig
    body_name: str  # fully-qualified (prefixed) name of the root body
    joint_names: List[str] = field(default_factory=list)  # fully-qualified
    actuator_names: Dict[str, str] = field(default_factory=dict)  # joint -> actuator
    #: Actuators that came with the model file (joint -> actuator); the rest
    #: are position servos added at spawn.
    model_actuators: Dict[str, str] = field(default_factory=dict)
    #: Every actuator of the robot, including tendon/site ones.
    all_actuators: List[str] = field(default_factory=list)
    targets: Dict[str, "_JointTarget"] = field(default_factory=dict)  # joint -> target
    #: Links by the name they have in the robot's own model.
    links: List[str] = field(default_factory=list)


@dataclass
class _JointTarget:
    """A commanded joint position, kept so that it survives a recompile."""

    goal: float
    max_velocity: float  # 0 = no limit
    max_force: float
    setpoint: float  # where the servo is told to be now (ramps toward goal)


@dataclass
class _ObjectEntry:
    model_path: str
    body_name: str
    metadata: Optional[Dict[str, Any]] = None


@dataclass
class _SensorEntry:
    config: SensorConfig
    robot_name: str
    body_name: str  # the link it is mounted on
    camera_name: Optional[str] = None  # for RGB/depth/semantic cameras


#: Names for a robot's root link, whatever its model calls it.
_ROOT_LINK_ALIASES = frozenset({"", "base", "base_link", "root"})


class MuJoCoBackend(SimulatorBackend):
    CEP_DEFAULT_M: float = 2.0  # GPS circular error probability (50%), meters
    """MuJoCo backend - real physics via the official `mujoco` Python bindings.

    Optimized for RL research and fast, dependency-light simulation. Unlike
    the Gazebo/Isaac Sim backends (which require infrastructure that is not
    available in a typical development sandbox), MuJoCo is a pip-installable
    physics engine with no GPU or external service dependency, so this
    backend performs genuine physics simulation rather than acting as a
    placeholder.
    """

    #: Default position-servo gains used for `set_joint_target` actuators.
    _DEFAULT_KP = 200.0
    _DEFAULT_KV = 20.0

    def __init__(self, seed: Optional[int] = None):
        if not MUJOCO_AVAILABLE:
            raise ImportError(
                "The 'mujoco' package is required to use MuJoCoBackend. "
                "Install it with `pip install mujoco` (or "
                "`pip install -e '.[physics]'` from backend/)."
            )

        self._config: Optional[SimulatorConfig] = None
        self._seed = seed
        self._rng = make_rng(seed)
        self._initialized = False
        self._paused = False
        self._rendering_enabled = True
        self._step_count = 0
        self._last_error: Optional[str] = None

        self._world_id: Optional[str] = None
        self._spec: Any = None
        self._model: Any = None
        self._data: Any = None

        self._robots: Dict[str, _RobotEntry] = {}
        self._objects: Dict[str, _ObjectEntry] = {}
        self._sensors: Dict[str, _SensorEntry] = {}
        # Runtime model changes, re-applied after every recompile.
        self._light_override: Optional[np.ndarray[Any, Any]] = None
        self._friction_override: Dict[str, List[float]] = {}  # body -> per-geom
        self._mass_override: Dict[str, Tuple[float, np.ndarray[Any, Any]]] = (
            {}
        )  # body -> mass, inertia
        self._geo_origin: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._gps_calls: Dict[str, int] = {}
        self._thermal_calls: Dict[str, int] = {}

        self._renderer: Optional["mujoco.Renderer"] = None
        self._renderer_size: Tuple[int, int] = (480, 640)  # (height, width)
        self._viewport_cam: Optional["mujoco.MjvCamera"] = None

        logger.info("Initialized MuJoCoBackend (mujoco %s)", mujoco.__version__)

    # ==================== INITIALIZATION & LIFECYCLE ====================

    def initialize(self, config: SimulatorConfig) -> None:
        logger.info("Initializing MuJoCo backend")
        self._config = config
        if config.seed is not None:
            self._seed = config.seed
        self._new_world(gravity=config.gravity, timestep_ms=config.timestep_ms)
        self._initialized = True

    def shutdown(self) -> None:
        self._initialized = False
        self._renderer = None
        logger.info("MuJoCo backend shutdown")

    def is_running(self) -> bool:
        return self._initialized

    # ==================== WORLD MANAGEMENT ====================

    def _new_world(self, gravity: Tuple[float, float, float], timestep_ms: float) -> None:
        """Build a fresh, empty MuJoCo world spec with a ground plane."""
        # A new world restarts the stochastic stream so recreating a world
        # with the same seed reproduces the same domain randomization.
        self._rng = make_rng(self._seed)
        spec = mujoco.MjSpec()
        spec.option.gravity = list(gravity)
        spec.option.timestep = max(timestep_ms, 1e-4) / 1000.0
        spec.worldbody.add_geom(
            name="ground",
            type=mujoco.mjtGeom.mjGEOM_PLANE,
            size=[0.0, 0.0, 0.05],
            rgba=[0.5, 0.5, 0.5, 1.0],
        )
        spec.worldbody.add_light(
            name="sun",
            pos=[0, 0, 5],
            diffuse=[0.6, 0.6, 0.6],
            type=mujoco.mjtLightType.mjLIGHT_DIRECTIONAL,
        )

        self._spec = spec
        self._robots.clear()
        self._objects.clear()
        self._sensors.clear()
        self._clear_overrides()
        self._step_count = 0
        self._recompile()

    def _recompile(self) -> None:
        """Recompile `MjModel`/`MjData` from the current spec.

        Structural changes (spawn/remove) require a fresh `MjModel`, which
        MuJoCo cannot patch in place. We snapshot the state and the commands
        (qpos/qvel, applied joint forces, actuator controls and activations)
        and restore them for everything that still exists, so spawning or
        removing one body does not disturb the others.
        """
        snapshot: Dict[str, Tuple[np.ndarray[Any, Any], np.ndarray[Any, Any]]] = {}
        applied: Dict[str, np.ndarray[Any, Any]] = {}
        controls: Dict[str, Tuple[float, np.ndarray[Any, Any]]] = {}
        prev_time = 0.0
        if self._model is not None and self._data is not None:
            prev_time = float(self._data.time)
            for jid in range(self._model.njnt):
                name = self._model.joint(jid).name
                if not name:
                    continue
                qadr = self._model.jnt_qposadr[jid]
                vadr = self._model.jnt_dofadr[jid]
                qdim = _joint_qpos_dim(self._model.jnt_type[jid])
                vdim = _joint_dof_dim(self._model.jnt_type[jid])
                snapshot[name] = (
                    self._data.qpos[qadr : qadr + qdim].copy(),
                    self._data.qvel[vadr : vadr + vdim].copy(),
                )
                applied[name] = self._data.qfrc_applied[vadr : vadr + vdim].copy()
            for aid in range(self._model.nu):
                name = self._model.actuator(aid).name
                if name:
                    controls[name] = (
                        float(self._data.ctrl[aid]),
                        self._data.act[_act_slice(self._model, aid)].copy(),
                    )

        model = self._spec.compile()
        data = mujoco.MjData(model)
        data.time = prev_time

        for jid in range(model.njnt):
            name = model.joint(jid).name
            if name in snapshot:
                qadr = model.jnt_qposadr[jid]
                vadr = model.jnt_dofadr[jid]
                old_qpos, old_qvel = snapshot[name]
                qdim = min(len(old_qpos), _joint_qpos_dim(model.jnt_type[jid]))
                vdim = min(len(old_qvel), _joint_dof_dim(model.jnt_type[jid]))
                data.qpos[qadr : qadr + qdim] = old_qpos[:qdim]
                data.qvel[vadr : vadr + vdim] = old_qvel[:vdim]
                data.qfrc_applied[vadr : vadr + vdim] = applied[name][:vdim]
        for aid in range(model.nu):
            name = model.actuator(aid).name
            if name in controls:
                ctrl, act = controls[name]
                data.ctrl[aid] = ctrl
                data.act[_act_slice(model, aid)] = act

        self._model = model
        self._data = data
        self._reapply_overrides()
        mujoco.mj_forward(model, data)
        self._renderer = None  # renderer is bound to the old model; rebuild lazily

    def _clear_overrides(self) -> None:
        self._light_override = None
        self._friction_override.clear()
        self._mass_override.clear()

    def _reapply_overrides(self) -> None:
        """Put runtime model changes back onto a freshly compiled model."""
        model = self._model
        if self._light_override is not None:
            n = min(len(self._light_override), model.nlight)
            model.light_diffuse[:n] = self._light_override[:n]
        for body_name, frictions in self._friction_override.items():
            for gid, mu in zip(self._body_geoms(body_name), frictions):
                model.geom_friction[gid, 0] = mu
        for body_name, (mass, inertia) in self._mass_override.items():
            bid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, body_name)
            if bid >= 0:
                model.body_mass[bid] = mass
                model.body_inertia[bid] = inertia
        if self._mass_override:
            mujoco.mj_setConst(model, mujoco.MjData(model))
        for entry in self._robots.values():
            for joint, target in entry.targets.items():
                self._apply_force_limit(entry, joint, target.max_force)

    def _body_geoms(self, body_name: str) -> List[int]:
        bid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_BODY, body_name)
        if bid < 0:
            return []
        return [g for g in range(self._model.ngeom) if self._model.geom_bodyid[g] == bid]

    def create_world(self, config: WorldConfig) -> str:
        logger.info(f"Creating MuJoCo world: {config.name}")
        timestep_ms = self._config.timestep_ms if self._config else 1.0
        if config.seed is not None:
            self._seed = config.seed
        self._new_world(gravity=config.gravity, timestep_ms=timestep_ms)
        self._world_id = config.name
        return config.name

    def load_world(self, world_path: str) -> str:
        logger.info(f"Loading MuJoCo world from: {world_path}")
        if not os.path.isfile(world_path):
            raise FileNotFoundError(f"World file not found: {world_path}")

        spec = mujoco.MjSpec.from_file(world_path)
        # Ensure a ground plane and light exist for worlds authored without one.
        has_ground = any(g.type == mujoco.mjtGeom.mjGEOM_PLANE for g in spec.worldbody.geoms)
        if not has_ground:
            spec.worldbody.add_geom(
                name="ground",
                type=mujoco.mjtGeom.mjGEOM_PLANE,
                size=[0.0, 0.0, 0.05],
                rgba=[0.5, 0.5, 0.5, 1.0],
            )

        self._spec = spec
        self._robots.clear()
        self._objects.clear()
        self._sensors.clear()
        self._clear_overrides()
        self._step_count = 0
        self._rng = make_rng(self._seed)
        self._recompile()

        self._world_id = os.path.splitext(os.path.basename(world_path))[0]
        return self._world_id

    def save_world(self, world_id: str, output_path: str) -> None:
        logger.info(f"Saving MuJoCo world to: {output_path}")
        if self._spec is None:
            raise RuntimeError("No world to save; call create_world() or load_world() first")
        xml_text = self._spec.to_xml()
        with open(output_path, "w") as f:
            f.write(xml_text)

    def get_world_info(self, world_id: str) -> Dict[str, Any]:
        info: Dict[str, Any] = {
            "world_id": world_id,
            "simulator": "mujoco",
            "robot_count": len(self._robots),
            "object_count": len(self._objects),
        }
        if self._model is not None:
            info.update(
                {
                    "body_count": int(self._model.nbody),
                    "joint_count": int(self._model.njnt),
                    "geom_count": int(self._model.ngeom),
                    "gravity": tuple(float(g) for g in self._model.opt.gravity),
                    "timestep_ms": float(self._model.opt.timestep) * 1000.0,
                }
            )
        return info

    # ==================== ROBOT MANAGEMENT ====================

    def _build_child_spec(self, model_path: str, scale: float = 1.0) -> "mujoco.MjSpec":
        """Load or synthesize a `MjSpec` for a spawned robot/object.

        - `"primitive:<shape>[:sx,sy,sz][:mass]"` synthesizes a simple rigid
          body (shape in {box, sphere, capsule, cylinder}).
        - An existing `.xml`/`.urdf`/`.mjcf` file is parsed natively by
          MuJoCo's own compiler (real MJCF/URDF loading).
        - Anything else raises `FileNotFoundError` (no fake success).

        `scale` multiplies a primitive's dimensions; its mass is unchanged.
        MuJoCo cannot rescale a whole model file (joints, inertias, meshes),
        so any other scale than 1 is refused there rather than ignored.
        """
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError(f"scale must be a positive number, got {scale!r}")
        if model_path.startswith("primitive:"):
            return _make_primitive_spec(model_path, scale)

        if not model_path or not os.path.isfile(model_path):
            raise FileNotFoundError(
                f"Model file not found: {model_path!r}. Provide a real MJCF/URDF "
                f"file path, or use 'primitive:<box|sphere|capsule|cylinder>' "
                f"for a synthetic rigid body."
            )

        if scale != 1.0:
            raise ValueError(
                f"scale={scale} is only supported for 'primitive:' shapes; "
                f"rescale {model_path!r} itself instead."
            )
        return mujoco.MjSpec.from_file(model_path)

    def spawn_robot(self, robot_config: RobotConfig) -> str:
        logger.info(f"Spawning robot in MuJoCo: {robot_config.name}")
        if robot_config.name in self._robots:
            raise ValueError(f"Robot already exists: {robot_config.name}")

        child = self._build_child_spec(robot_config.model_path, robot_config.scale)
        prefix = f"{robot_config.name}_"

        root_bodies = list(child.worldbody.bodies)
        if root_bodies and not robot_config.fixed_base:
            root = root_bodies[0]
            if not list(root.joints):
                root.add_freejoint(name="freejoint")
        _name_anonymous_elements(child)
        _exclude_static_base_contacts(child)

        # Snapshot names as plain strings *before* attach(), which renames
        # the child spec's elements in place to include the prefix.
        root_body_name = root_bodies[0].name if root_bodies else None
        links = [b.name for b in child.bodies if b.name != "world"]
        joint_names_before = [j.name for j in child.joints]
        own_actuators = {
            a.target: a.name
            for a in child.actuators
            if a.trntype in (mujoco.mjtTrn.mjTRN_JOINT, mujoco.mjtTrn.mjTRN_JOINTINPARENT)
        }
        all_actuators = [a.name for a in child.actuators]

        # Real closed-loop position control: attach a position servo to every
        # hinge/slide joint without an actuator of its own. Free and ball
        # joints are not position-controlled (a servo there would tie the base
        # to the spot), nor are the vertices of a deformable body.
        servos: Dict[str, str] = {}
        gainprm = [0.0] * 10
        gainprm[0] = self._DEFAULT_KP
        biasprm = [0.0] * 10
        biasprm[1] = -self._DEFAULT_KP
        biasprm[2] = -self._DEFAULT_KV
        for jname in _servo_joint_names(child):
            if jname in own_actuators:
                continue
            act_name = f"act_{jname}"
            child.add_actuator(
                name=act_name,
                target=jname,
                trntype=mujoco.mjtTrn.mjTRN_JOINT,
                gaintype=mujoco.mjtGain.mjGAIN_FIXED,
                gainprm=gainprm,
                biastype=mujoco.mjtBias.mjBIAS_AFFINE,
                biasprm=biasprm,
                ctrlrange=[-1e6, 1e6],
                ctrllimited=True,
            )
            servos[jname] = act_name
            all_actuators.append(act_name)

        # Explicit Euler makes these servos chatter on light links (the
        # damping term overshoots within one step); implicitfast integrates
        # that term implicitly. Only the default integrator is replaced.
        if servos and self._spec.option.integrator == mujoco.mjtIntegrator.mjINT_EULER:
            self._spec.option.integrator = mujoco.mjtIntegrator.mjINT_IMPLICITFAST

        frame = self._spec.worldbody.add_frame(
            pos=list(robot_config.position),
            quat=_xyzw_to_wxyz(robot_config.rotation),
        )
        self._spec.attach(child, prefix=prefix, frame=frame)

        try:
            self._recompile()
        except Exception as exc:  # pragma: no cover - defensive
            self._last_error = str(exc)
            raise RuntimeError(f"Failed to spawn robot {robot_config.name}: {exc}") from exc

        body_name = f"{prefix}{root_body_name}" if root_body_name else prefix.rstrip("_")
        entry = _RobotEntry(
            config=robot_config,
            body_name=body_name,
            joint_names=[f"{prefix}{j}" for j in joint_names_before],
            actuator_names={
                f"{prefix}{j}": f"{prefix}{a}" for j, a in {**own_actuators, **servos}.items()
            },
            model_actuators={f"{prefix}{j}": f"{prefix}{a}" for j, a in own_actuators.items()},
            all_actuators=[f"{prefix}{a}" for a in all_actuators],
            links=links,
        )
        self._robots[robot_config.name] = entry
        return robot_config.name

    def remove_robot(self, robot_name: str) -> None:
        if robot_name not in self._robots:
            return
        entry = self._robots.pop(robot_name)
        self._friction_override.pop(entry.body_name, None)
        self._mass_override.pop(entry.body_name, None)
        # Its sensors go with it; their cameras are deleted with the links.
        self._sensors = {k: v for k, v in self._sensors.items() if v.robot_name != robot_name}
        try:
            body = self._spec.body(entry.body_name)
            self._spec.delete(body)
            self._recompile()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Failed to cleanly remove robot {robot_name}: {exc}")

    def reset_robot(self, robot_name: str) -> None:
        entry = self._robots.get(robot_name)
        if entry is None:
            raise KeyError(f"Robot not found: {robot_name}")
        for jname in entry.joint_names:
            jid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_JOINT, jname)
            if jid < 0:
                continue
            qadr = self._model.jnt_qposadr[jid]
            vadr = self._model.jnt_dofadr[jid]
            qdim = _joint_qpos_dim(self._model.jnt_type[jid])
            vdim = _joint_dof_dim(self._model.jnt_type[jid])
            self._data.qpos[qadr : qadr + qdim] = self._model.qpos0[qadr : qadr + qdim]
            self._data.qvel[vadr : vadr + vdim] = 0.0
        mujoco.mj_forward(self._model, self._data)

    def _body_state(self, body_name: str) -> Tuple[
        Tuple[float, float, float],
        Tuple[float, float, float, float],
        Tuple[float, float, float],
        Tuple[float, float, float],
    ]:
        bid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_BODY, body_name)
        if bid < 0:
            raise KeyError(f"Body not found in compiled model: {body_name}")

        pos = tuple(float(v) for v in self._data.xpos[bid])
        rot = _wxyz_to_xyzw(self._data.xquat[bid])

        vel6 = np.zeros(6)
        # XBODY: velocity of the body frame, the point whose position we report
        # (BODY would be the centre of mass, in the inertia axes).
        mujoco.mj_objectVelocity(self._model, self._data, mujoco.mjtObj.mjOBJ_XBODY, bid, vel6, 0)
        angular = tuple(float(v) for v in vel6[0:3])
        linear = tuple(float(v) for v in vel6[3:6])
        return pos, rot, linear, angular

    def get_robot_state(self, robot_name: str) -> RobotState:
        entry = self._robots.get(robot_name)
        if entry is None:
            raise KeyError(f"Robot not found: {robot_name}")

        position, rotation, linear_velocity, angular_velocity = self._body_state(entry.body_name)

        joint_positions: Dict[str, float] = {}
        joint_velocities: Dict[str, float] = {}
        joint_forces: Dict[str, float] = {}
        for jname in entry.joint_names:
            jid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_JOINT, jname)
            if jid < 0:
                continue
            short = jname[len(f"{robot_name}_") :]
            qadr = self._model.jnt_qposadr[jid]
            vadr = self._model.jnt_dofadr[jid]
            joint_positions[short] = float(self._data.qpos[qadr])
            joint_velocities[short] = float(self._data.qvel[vadr])
            joint_forces[short] = self._joint_force(vadr)

        return RobotState(
            robot_name=robot_name,
            position=position,
            rotation=rotation,
            linear_velocity=linear_velocity,
            angular_velocity=angular_velocity,
            joint_positions=joint_positions,
            joint_velocities=joint_velocities,
            joint_forces=joint_forces,
            timestamp=float(self._data.time),
        )

    def set_robot_pose(
        self,
        robot_name: str,
        position: Tuple[float, float, float],
        rotation: Tuple[float, float, float, float],
    ) -> None:
        entry = self._robots.get(robot_name)
        if entry is None:
            raise KeyError(f"Robot not found: {robot_name}")

        bid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_BODY, entry.body_name)
        jadr = self._model.body_jntadr[bid]
        jnum = self._model.body_jntnum[bid]
        if jnum == 1 and self._model.jnt_type[jadr] == mujoco.mjtJoint.mjJNT_FREE:
            qadr = self._model.jnt_qposadr[jadr]
            self._data.qpos[qadr : qadr + 3] = position
            self._data.qpos[qadr + 3 : qadr + 7] = _xyzw_to_wxyz(rotation)
            mujoco.mj_forward(self._model, self._data)
        else:
            raise RuntimeError(
                f"Cannot reposition robot '{robot_name}' at runtime: its base is "
                f"fixed (fixed_base=True or no free joint). Fixed-base pose is set "
                f"at spawn time via RobotConfig.position/rotation."
            )

    def set_joint_target(
        self,
        robot_name: str,
        joint_name: str,
        target_value: float,
        velocity: float = 0.0,
        force: float = 1000.0,
    ) -> None:
        """Drive a joint to a position and hold it there.

        Args:
            velocity: Maximum speed on the way there (rad/s or m/s); 0 means
                no limit.
            force: Maximum force/torque the actuator may use.

        Works for the servos added at spawn and for a model's own position,
        velocity and torque actuators. An actuator's own control and force
        limits still apply. Others (e.g. muscles) raise `ValueError`; command
        them with `set_actuator_control`.
        """
        entry = self._robots.get(robot_name)
        if entry is None:
            raise KeyError(f"Robot not found: {robot_name}")
        full_joint = f"{robot_name}_{joint_name}"
        actuator_name = entry.actuator_names.get(full_joint)
        if actuator_name is None:
            raise KeyError(
                f"No controllable actuator for joint '{joint_name}' on robot "
                f"'{robot_name}'. Controllable joints: "
                f"{self.get_robot_info(robot_name)['actuated_joints']}"
            )
        if velocity < 0 or force <= 0:
            raise ValueError("velocity must be >= 0 and force must be > 0")
        aid = self._actuator_id(actuator_name)
        if _actuator_kind(self._model, aid) is None:
            raise ValueError(
                f"Actuator '{actuator_name}' of joint '{joint_name}' is not a position, "
                f"velocity or torque actuator; use set_actuator_control()."
            )
        current = float(self._data.qpos[self._joint_qpos_adr(full_joint)])
        entry.targets[full_joint] = _JointTarget(
            goal=float(target_value),
            max_velocity=float(velocity),
            max_force=float(force),
            setpoint=current if velocity > 0 else float(target_value),
        )
        self._apply_force_limit(entry, full_joint, float(force))
        self._drive_joint(entry, full_joint)

    def set_actuator_control(self, robot_name: str, actuator_name: str, value: float) -> None:
        """Write a raw control to one of the model's actuators.

        The meaning of `value` is the model's own (torque for a `<motor>`,
        position for a `<position>`, ...). Replaces a joint target set on the
        same actuator.
        """
        entry = self._robots.get(robot_name)
        if entry is None:
            raise KeyError(f"Robot not found: {robot_name}")
        full = f"{robot_name}_{actuator_name}"
        if full not in entry.all_actuators:
            raise KeyError(
                f"No actuator '{actuator_name}' on robot '{robot_name}'. Actuators: "
                f"{self.get_robot_info(robot_name)['actuators']}"
            )
        aid = self._actuator_id(full)
        for joint, name in entry.actuator_names.items():
            if name == full and entry.targets.pop(joint, None) is not None:
                self._restore_force_limit(full)
        self._data.ctrl[aid] = value

    def _actuator_id(self, name: str) -> int:
        aid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_ACTUATOR, name)
        if aid < 0:
            raise KeyError(f"Actuator not found in compiled model: {name}")
        return int(aid)

    def _joint_qpos_adr(self, name: str) -> int:
        jid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_JOINT, name)
        if jid < 0:
            raise KeyError(f"Joint not found: {name}")
        return int(self._model.jnt_qposadr[jid])

    def _restore_force_limit(self, actuator_name: str) -> None:
        """Back to the force limits the model was compiled with."""
        aid = self._actuator_id(actuator_name)
        spec_act = self._spec.actuator(actuator_name)
        lo, hi = (float(v) for v in spec_act.forcerange)
        self._model.actuator_forcerange[aid] = (lo, hi)
        self._model.actuator_forcelimited[aid] = int(lo < hi)

    def _apply_force_limit(self, entry: _RobotEntry, joint: str, force: float) -> None:
        """Cap an actuator so the *joint* never sees more than `force`."""
        name = entry.actuator_names[joint]
        self._restore_force_limit(name)
        aid = self._actuator_id(name)
        gear = abs(float(self._model.actuator_gear[aid, 0])) or 1.0
        limit = force / gear
        if self._model.actuator_forcelimited[aid]:
            lo, hi = self._model.actuator_forcerange[aid]
            limits = (max(float(lo), -limit), min(float(hi), limit))
        else:
            limits = (-limit, limit)
        self._model.actuator_forcerange[aid] = limits
        self._model.actuator_forcelimited[aid] = 1

    #: Bandwidth (rad/s) of the loop closed around a model's own motors.
    _MOTOR_LOOP_RATE = 20.0

    def _drive_joint(self, entry: _RobotEntry, joint: str) -> None:
        """Write the control that takes a joint toward its target."""
        target = entry.targets[joint]
        model, data = self._model, self._data
        if target.max_velocity > 0:
            step = target.max_velocity * float(model.opt.timestep)
            target.setpoint += float(np.clip(target.goal - target.setpoint, -step, step))

        aid = self._actuator_id(entry.actuator_names[joint])
        gain = float(model.actuator_gainprm[aid, 0])
        gear = float(model.actuator_gear[aid, 0])
        kind = _actuator_kind(model, aid)
        if kind == "position":
            kp = -float(model.actuator_biasprm[aid, 1])
            data.ctrl[aid] = target.setpoint * gear * kp / gain
            return

        jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, joint)
        dof = int(model.jnt_dofadr[jid])
        error = target.setpoint - float(data.qpos[model.jnt_qposadr[jid]])
        rate = self._MOTOR_LOOP_RATE
        speed = float(data.qvel[dof])
        # Torque for a critically damped approach, scaled by the joint's own
        # inertia, plus what it takes to hold against gravity and Coriolis.
        torque = float(model.dof_M0[dof]) * (rate**2 * error - 2.0 * rate * speed)
        torque += float(data.qfrc_bias[dof] - data.qfrc_passive[dof])
        bias = model.actuator_biasprm[aid]
        # force = gain*ctrl + bias0 + bias2*(gear*speed); joint sees gear*force
        offset = float(bias[0] + bias[2] * gear * speed) if kind == "velocity" else 0.0
        data.ctrl[aid] = (torque / gear - offset) / gain

    def _drive_moving_targets(self) -> None:
        """Update every target whose control changes from step to step."""
        for entry in self._robots.values():
            for joint, target in entry.targets.items():
                if joint in entry.model_actuators or target.setpoint != target.goal:
                    self._drive_joint(entry, joint)

    def apply_joint_force(self, robot_name: str, joint_name: str, force: float) -> None:
        entry = self._robots.get(robot_name)
        if entry is None:
            raise KeyError(f"Robot not found: {robot_name}")
        full_joint = f"{robot_name}_{joint_name}"
        jid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_JOINT, full_joint)
        if jid < 0:
            raise KeyError(f"Joint not found: {joint_name}")
        vadr = self._model.jnt_dofadr[jid]
        self._data.qfrc_applied[vadr] = force

    def get_joint_state(self, robot_name: str, joint_name: str) -> Dict[str, float]:
        entry = self._robots.get(robot_name)
        if entry is None:
            raise KeyError(f"Robot not found: {robot_name}")
        full_joint = f"{robot_name}_{joint_name}"
        jid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_JOINT, full_joint)
        if jid < 0:
            raise KeyError(f"Joint not found: {joint_name}")
        qadr = self._model.jnt_qposadr[jid]
        vadr = self._model.jnt_dofadr[jid]
        return {
            "position": float(self._data.qpos[qadr]),
            "velocity": float(self._data.qvel[vadr]),
            "force": self._joint_force(vadr),
        }

    def _joint_force(self, dof: int) -> float:
        """Force/torque driving a joint: actuators plus `apply_joint_force`."""
        return float(self._data.qfrc_actuator[dof] + self._data.qfrc_applied[dof])

    # ==================== OBJECT/ASSET MANAGEMENT ====================

    def spawn_object(
        self,
        name: str,
        model_path: str,
        position: Tuple[float, float, float],
        rotation: Tuple[float, float, float, float],
        scale: float = 1.0,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        if name in self._objects:
            raise ValueError(f"Object already exists: {name}")

        static = bool((metadata or {}).get("static", False))
        child = self._build_child_spec(model_path, scale)
        prefix = f"{name}_"

        root_bodies = list(child.worldbody.bodies)
        if root_bodies and not static and not list(root_bodies[0].joints):
            root_bodies[0].add_freejoint(name="freejoint")
        _name_anonymous_elements(child)

        # Snapshot the name as a plain string *before* attach(), which
        # renames the child spec's elements in place to include the prefix.
        root_body_name = root_bodies[0].name if root_bodies else None

        frame = self._spec.worldbody.add_frame(pos=list(position), quat=_xyzw_to_wxyz(rotation))
        self._spec.attach(child, prefix=prefix, frame=frame)
        self._recompile()

        body_name = f"{prefix}{root_body_name}" if root_body_name else prefix.rstrip("_")
        self._objects[name] = _ObjectEntry(
            model_path=model_path, body_name=body_name, metadata=metadata
        )
        return name

    def remove_object(self, object_name: str) -> None:
        if object_name not in self._objects:
            return
        entry = self._objects.pop(object_name)
        self._friction_override.pop(entry.body_name, None)
        self._mass_override.pop(entry.body_name, None)
        try:
            body = self._spec.body(entry.body_name)
            self._spec.delete(body)
            self._recompile()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Failed to cleanly remove object {object_name}: {exc}")

    def get_object_state(self, object_name: str) -> ObjectState:
        entry = self._objects.get(object_name)
        if entry is None:
            raise KeyError(f"Object not found: {object_name}")
        position, rotation, linear_velocity, angular_velocity = self._body_state(entry.body_name)
        return ObjectState(
            object_name=object_name,
            position=position,
            rotation=rotation,
            linear_velocity=linear_velocity,
            angular_velocity=angular_velocity,
            timestamp=float(self._data.time),
        )

    def set_object_pose(
        self,
        object_name: str,
        position: Tuple[float, float, float],
        rotation: Tuple[float, float, float, float],
    ) -> None:
        entry = self._objects.get(object_name)
        if entry is None:
            raise KeyError(f"Object not found: {object_name}")
        bid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_BODY, entry.body_name)
        jadr = self._model.body_jntadr[bid]
        jnum = self._model.body_jntnum[bid]
        if jnum == 1 and self._model.jnt_type[jadr] == mujoco.mjtJoint.mjJNT_FREE:
            qadr = self._model.jnt_qposadr[jadr]
            self._data.qpos[qadr : qadr + 3] = position
            self._data.qpos[qadr + 3 : qadr + 7] = _xyzw_to_wxyz(rotation)
            mujoco.mj_forward(self._model, self._data)
        else:
            raise RuntimeError(
                f"Cannot reposition static object '{object_name}' at runtime "
                f"(spawned with metadata={{'static': True}})."
            )

    # ==================== SENSOR MANAGEMENT ====================

    def _link_body(self, robot_name: str, parent_link: str) -> str:
        """Body of the link a sensor is mounted on.

        A link goes by its name in the robot's model, with or without
        `<robot>/` in front (as in a manifest's `parent_frame`). `base`,
        `base_link` and `root` also mean the root link where the model has no
        link of that name.
        """
        robot = self._robots.get(robot_name)
        if robot is None:
            return "world"
        link = parent_link
        for prefix in (f"{robot_name}/", "robot/"):  # "robot/base": manifest default
            if link.startswith(prefix):
                link = link[len(prefix) :]
                break
        if link in robot.links:
            return f"{robot_name}_{link}"
        if link in _ROOT_LINK_ALIASES or link == robot_name:
            return robot.body_name
        raise ValueError(
            f"Robot {robot_name!r} has no link {parent_link!r} to mount a sensor on. "
            f"Its links: {', '.join(robot.links)}"
        )

    def attach_sensor(self, robot_name: str, sensor_config: SensorConfig) -> str:
        if robot_name not in self._robots and robot_name != "__world__":
            raise KeyError(f"Robot not found: {robot_name}")
        if sensor_config.sensor_type == SensorType.RADAR:
            raise NotImplementedError("Radar is not simulated by the MuJoCo backend")
        sensor_id = f"{robot_name}_{sensor_config.name}"
        parent_body = self._link_body(robot_name, sensor_config.parent_link)

        camera_name = None
        if sensor_config.sensor_type in (
            SensorType.RGB_CAMERA,
            SensorType.DEPTH_CAMERA,
            SensorType.SEMANTIC_CAMERA,
            SensorType.INSTANCE_SEGMENTATION,
            SensorType.THERMAL_CAMERA,
        ):
            body = self._spec.body(parent_body)
            camera_name = f"{sensor_id}_cam"
            body.add_camera(
                name=camera_name,
                pos=list(sensor_config.position),
                quat=_xyzw_to_wxyz(sensor_config.rotation),
                fovy=float(getattr(sensor_config, "fov", 45.0)),  # vertical, degrees
            )
            # The offscreen buffer (640x480 by default) must fit the image.
            view = self._spec.visual.global_
            view.offwidth = max(view.offwidth, int(getattr(sensor_config, "width", 0)))
            view.offheight = max(view.offheight, int(getattr(sensor_config, "height", 0)))
            self._recompile()

        self._sensors[sensor_id] = _SensorEntry(
            config=sensor_config,
            robot_name=robot_name,
            body_name=parent_body,
            camera_name=camera_name,
        )
        return sensor_id

    def remove_sensor(self, robot_name: str, sensor_name: str) -> None:
        sensor_id = f"{robot_name}_{sensor_name}"
        entry = self._sensors.pop(sensor_id, None)
        if entry and entry.camera_name:
            try:
                cam = self._spec.camera(entry.camera_name)
                self._spec.delete(cam)
                self._recompile()
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(f"Failed to remove sensor camera: {exc}")

    def get_sensor_data(self, robot_name: str, sensor_name: str) -> SensorData:
        sensor_id = f"{robot_name}_{sensor_name}"
        entry = self._sensors.get(sensor_id)
        if entry is None:
            raise KeyError(f"Sensor not found: {sensor_id}")

        if entry.config.sensor_type == SensorType.LIDAR:
            raw = self.get_lidar_scan(robot_name, sensor_name)
        elif entry.config.sensor_type == SensorType.IMU:
            raw = self.get_imu_data(robot_name, sensor_name)
        elif entry.config.sensor_type == SensorType.GPS:
            cep = getattr(entry.config, "cep_m", None)
            raw = self.get_gps_data(robot_name, cep_m=cep, sensor_name=sensor_name)
        elif entry.camera_name and entry.config.sensor_type == SensorType.THERMAL_CAMERA:
            raw = self.get_thermal_image(robot_name, sensor_name)
        elif entry.config.sensor_type == SensorType.CONTACT_SENSOR:
            raw = self.get_contact_data(robot_name)
        elif entry.camera_name:
            kind = entry.config.sensor_type
            raw = self.get_camera_image(
                robot_name,
                sensor_name,
                include_depth=kind == SensorType.DEPTH_CAMERA,
                include_segmentation=kind
                in (SensorType.SEMANTIC_CAMERA, SensorType.INSTANCE_SEGMENTATION),
            )
        else:
            raise NotImplementedError(
                f"{entry.config.sensor_type.value} is not simulated by the MuJoCo backend"
            )

        # Where the sensor is now: its link may move relative to the robot.
        position, rotation = self._sensor_pose(entry)
        quat = np.zeros(4)
        mujoco.mju_mat2Quat(quat, rotation.ravel())
        return SensorData(
            sensor_name=sensor_id,
            sensor_type=entry.config.sensor_type,
            timestamp=float(self._data.time),
            raw_data=raw,
            metadata={
                "pose_world": {
                    "position": [float(v) for v in position],
                    "quaternion_xyzw": list(_wxyz_to_xyzw(quat)),
                }
            },
        )

    def _sensor_pose(
        self, entry: _SensorEntry
    ) -> Tuple[np.ndarray[Any, Any], np.ndarray[Any, Any]]:
        """World position and rotation matrix of a sensor on its link."""
        mount = np.zeros(9)
        mujoco.mju_quat2Mat(mount, np.array(_xyzw_to_wxyz(entry.config.rotation), dtype=np.float64))
        bid = self._body_id(entry.body_name)
        link = self._data.xmat[bid].reshape(3, 3)
        position = np.array(entry.config.position, dtype=np.float64)
        return self._data.xpos[bid] + link @ position, link @ mount.reshape(3, 3)

    def _body_id(self, body_name: str) -> int:
        return int(mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_BODY, body_name))

    def _robot_geoms(self, robot_name: str) -> frozenset[int]:
        """Geoms of a robot's whole body tree."""
        robot = self._robots.get(robot_name)
        if robot is None:
            return frozenset()
        model = self._model
        root = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, robot.body_name)
        inside = {root}
        for bid in range(root + 1, model.nbody):  # parents come before children
            if int(model.body_parentid[bid]) in inside:
                inside.add(bid)
        return frozenset(g for g in range(model.ngeom) if int(model.geom_bodyid[g]) in inside)

    def get_contact_data(self, robot_name: str) -> Dict[str, Any]:
        """What a robot is touching: every contact on any of its links."""
        if robot_name not in self._robots:
            raise KeyError(f"Robot not found: {robot_name}")
        own = self._robot_geoms(robot_name)
        contacts = [
            info
            for pair, info in zip(self._data.contact.geom, self.get_contacts())
            if int(pair[0]) in own or int(pair[1]) in own
        ]
        return {
            "in_contact": bool(contacts),
            "contacts": contacts,
            "max_force": max((c.force_magnitude for c in contacts), default=0.0),
            "timestamp": float(self._data.time),
        }

    def _new_renderer(self, width: int, height: int) -> Any:
        try:
            return mujoco.Renderer(self._model, height=height, width=width)
        except mujoco.FatalError as exc:
            if "OpenGL" not in str(exc):
                raise  # e.g. an image larger than the model's off-screen buffer
            raise RuntimeError(
                "MuJoCo cannot draw camera images here: there is no OpenGL display. "
                "On a machine without a screen, set MUJOCO_GL=egl (GPU) or "
                "MUJOCO_GL=osmesa (needs the libosmesa6 package) before starting Python."
            ) from exc

    def _without_background(self, depth: np.ndarray[Any, Any]) -> np.ndarray[Any, Any]:
        """Depth in metres, infinite where no surface was seen (as in LiDAR ranges).

        MuJoCo gives those pixels the distance of the far clipping plane, give or
        take the rounding of a 24-bit depth buffer.
        """
        planes = self._model.vis.map
        far = planes.zfar * self._model.stat.extent
        rounding = planes.zfar / planes.znear * 2.0**-23
        return np.where(depth >= far * (1.0 - rounding), np.float32(np.inf), depth)

    def get_camera_image(
        self,
        robot_name: str,
        camera_name: str,
        include_depth: bool = False,
        include_segmentation: bool = False,
    ) -> Dict[str, Any]:
        sensor_id = f"{robot_name}_{camera_name}"
        entry = self._sensors.get(sensor_id)
        if entry is None or not entry.camera_name:
            raise KeyError(f"Camera sensor not found: {sensor_id}")
        if not self._rendering_enabled:
            raise RuntimeError("Rendering is disabled; call enable_rendering() first")

        width = getattr(entry.config, "width", 640)
        height = getattr(entry.config, "height", 480)
        renderer = self._new_renderer(width, height)
        try:
            renderer.update_scene(self._data, camera=entry.camera_name)
            rgb = renderer.render().copy()

            result: Dict[str, Any] = {"rgb": rgb, "timestamp": float(self._data.time)}

            if include_depth:
                renderer.enable_depth_rendering()
                renderer.update_scene(self._data, camera=entry.camera_name)
                result["depth"] = self._without_background(renderer.render())
                renderer.disable_depth_rendering()

            if include_segmentation:
                renderer.enable_segmentation_rendering()
                renderer.update_scene(self._data, camera=entry.camera_name)
                result["segmentation"] = renderer.render().copy()
                renderer.disable_segmentation_rendering()

            return result
        finally:
            renderer.close()

    def get_lidar_scan(self, robot_name: str, lidar_name: str) -> Dict[str, Any]:
        sensor_id = f"{robot_name}_{lidar_name}"
        entry = self._sensors.get(sensor_id)
        if entry is None:
            raise KeyError(f"Lidar sensor not found: {sensor_id}")

        cfg = entry.config
        num_beams = getattr(cfg, "num_beams", 32)
        max_range = getattr(cfg, "max_range", 100.0)
        h_fov = getattr(cfg, "horizontal_fov", 360.0)

        # The scan plane turns with the robot and with the sensor's mount.
        origin, rotation = self._sensor_pose(entry)
        own_geoms = self._robot_geoms(robot_name)

        points = np.zeros((num_beams, 3), dtype=np.float32)
        ranges = np.full(num_beams, np.inf, dtype=np.float32)
        intensities = np.zeros(num_beams, dtype=np.float32)

        angles = np.linspace(0, np.deg2rad(h_fov), num_beams, endpoint=False)
        for i, angle in enumerate(angles):
            direction = rotation @ np.array([np.cos(angle), np.sin(angle), 0.0])
            dist = self._ray_past(origin, direction, own_geoms, max_range)
            if dist is not None and dist >= 0 and dist <= max_range:
                points[i] = origin + direction * dist
                ranges[i] = dist
                intensities[i] = 1.0 - (dist / max_range)
            else:
                points[i] = origin + direction * max_range
                intensities[i] = 0.0

        return {
            "points": points,  # world frame; at max_range where nothing was hit
            "ranges": ranges,  # inf where nothing was hit
            "intensities": intensities,
            "timestamps": np.full(num_beams, self._data.time, dtype=np.float64),
            "num_points": num_beams,
        }

    def _ray_past(
        self,
        origin: np.ndarray[Any, Any],
        direction: np.ndarray[Any, Any],
        skip: frozenset[int],
        max_range: float,
    ) -> float:
        """Distance to the first surface not in `skip`, or -1.

        A sensor sits inside its robot's own geometry, which must not block it.
        """
        geomid = np.array([-1], dtype=np.int32)
        travelled = 0.0
        while travelled <= max_range:
            start = origin + direction * travelled
            dist = mujoco.mj_ray(self._model, self._data, start, direction, None, 1, -1, geomid)
            if dist < 0:
                return -1.0
            travelled += float(dist)
            if int(geomid[0]) not in skip:
                return travelled
            travelled += 1e-6  # step through the robot's own surface
        return -1.0

    def get_imu_data(self, robot_name: str, imu_name: str) -> Dict[str, Any]:
        sensor_id = f"{robot_name}_{imu_name}"
        entry = self._sensors.get(sensor_id)
        if entry is None:
            raise KeyError(f"IMU sensor not found: {sensor_id}")

        if robot_name not in self._robots:
            raise KeyError(f"Robot not found: {robot_name}")

        bid = self._body_id(entry.body_name)
        frame = mujoco.mjtObj.mjOBJ_XBODY
        # Read the solver's own acceleration, so the reading does not depend on
        # how often the sensor is polled. MuJoCo reports proper acceleration
        # (gravity's reaction included): +g at rest, zero in free fall.
        mujoco.mj_rnePostConstraint(self._model, self._data)
        vel6, acc6 = np.zeros(6), np.zeros(6)
        mujoco.mj_objectVelocity(self._model, self._data, frame, bid, vel6, 1)
        mujoco.mj_objectAcceleration(self._model, self._data, frame, bid, acc6, 1)
        omega, alpha, accel = vel6[:3], acc6[:3], acc6[3:]
        if self._model.body_weldid[bid] == 0:  # bolted to the world
            # Older MuJoCo versions report zero for bodies that cannot move.
            accel = self._data.xmat[bid].reshape(3, 3).T @ -self._model.opt.gravity

        # From the body origin to the mount point, then into the sensor's axes.
        lever = np.array(entry.config.position, dtype=np.float64)
        accel = accel + np.cross(alpha, lever) + np.cross(omega, np.cross(omega, lever))
        _, world_from_sensor = self._sensor_pose(entry)
        sensor_from_body = world_from_sensor.T @ self._data.xmat[bid].reshape(3, 3)
        quat = np.zeros(4)
        mujoco.mju_mat2Quat(quat, world_from_sensor.ravel())
        return {
            "accel": tuple(float(v) for v in sensor_from_body @ accel),
            "gyro": tuple(float(v) for v in sensor_from_body @ omega),
            "quat": _wxyz_to_xyzw(quat),
            "timestamp": float(self._data.time),
        }

    _AMBIENT_C: float = AMBIENT_TEMP_C
    _ENTITY_TEMPS_C = ENTITY_TEMPS_C
    _THERMAL_NOISE_STD_C: float = 0.2

    def _thermal_apparent(
        self, object_temp_c: float, material: str, ambient_temp_c: float
    ) -> float:
        """Apparent brightness temperature via the shared emissivity model."""
        model = ThermalEmissivityModel()
        return float(model.apparent_temperature(object_temp_c, material, ambient_temp_c))

    def _thermal_body_temps(self) -> Dict[str, float]:
        """Body name -> true temperature (degC) for entities in the scene."""
        out: Dict[str, float] = {"world": self._AMBIENT_C}
        for name, entry in self._robots.items():
            for link in entry.links:
                out[f"{name}_{link}"] = self._ENTITY_TEMPS_C.get("robot", 35.0)
        for entry in self._objects.values():
            etype = (entry.metadata or {}).get("entity_type", "static")
            out[entry.body_name] = self._ENTITY_TEMPS_C.get(etype, self._AMBIENT_C)
        return out

    def get_thermal_image(self, robot_name: str, camera_name: str) -> Dict[str, Any]:
        """Ray-grid thermal generator: material emissivity (shared model from
        src/sensors/noise_models.py) rendered against scene entities.

        Background/unknown bodies sit at ambient; contact-related material
        classes reuse the SimulationEngine emissivity constants via
        ThermalEmissivityModel.
        """
        sensor_id = f"{robot_name}_{camera_name}"
        entry = self._sensors.get(sensor_id)
        if entry is None or not entry.camera_name:
            raise KeyError(f"Camera sensor not found: {sensor_id}")
        width = int(getattr(entry.config, "width", 64))
        height = int(getattr(entry.config, "height", 48))
        fov = float(getattr(entry.config, "fov", 90.0))

        cam_id = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_CAMERA, entry.camera_name)
        origin = np.array(self._data.cam_xpos[cam_id], dtype=np.float64)
        R = self._data.cam_xmat[cam_id].reshape(3, 3)

        f_y = 0.5 * height / math.tan(math.radians(fov) / 2.0)
        f_x = f_y  # work in a square-pixel approximation
        cx, cy = width / 2.0, height / 2.0

        body_temps = self._thermal_body_temps()
        ambient = self._AMBIENT_C
        # Exclude the link the camera is on: it sits inside its geometry.
        body_exclude = self._body_id(entry.body_name) if robot_name in self._robots else -1

        cols = np.arange(width) - cx
        rows = cy - np.arange(height)
        rays = []
        for r in rows:
            for c in cols:
                d_cam = np.array([c / f_x, r / f_y, -1.0])
                d_world = R @ d_cam
                n = np.linalg.norm(d_world)
                rays.append(d_world / n if n > 0 else d_world)
        geom_id = np.array([-1], dtype=np.int32)
        temps = np.zeros(height * width, dtype=np.float32)
        for idx, d in enumerate(rays):
            dist = mujoco.mj_ray(
                self._model,
                self._data,
                origin,
                d,
                None,
                1,
                body_exclude,
                geom_id,
            )
            if dist is not None and dist >= 0 and geom_id[0] >= 0:
                bid = int(self._model.geom_bodyid[geom_id[0]])
                bname = self._model.body(bid).name
                # A part of an object is as warm as the object.
                root = self._model.body(int(self._model.body_rootid[bid])).name
                obj_temp = body_temps.get(bname, body_temps.get(root, ambient))
                material = "asphalt" if bname == "world" else "concrete"
            else:
                obj_temp = ambient
                material = "asphalt"
            temps[idx] = self._thermal_apparent(obj_temp, material, ambient)

        call_index = self._thermal_calls.get(sensor_id, 0)
        self._thermal_calls[sensor_id] = call_index + 1
        rng = np.random.default_rng((self._noise_seed(), call_index, 7919))
        noise = rng.normal(0.0, self._THERMAL_NOISE_STD_C, temps.shape)
        temps = np.clip(temps + noise, ambient - 3.0, 60.0).astype(np.float32)

        return {
            "image": temps.reshape(height, width),
            "width": width,
            "height": height,
            "fov": fov,
            "ambient_temp_c": ambient,
            "timestamp": float(self._data.time),
        }

    # ==================== PHYSICS & DYNAMICS ====================

    def set_gravity(self, gravity: Tuple[float, float, float]) -> None:
        self._spec.option.gravity = list(gravity)
        if self._model is not None:
            self._model.opt.gravity[:] = gravity

    def set_geo_origin(self, lat: float, lon: float, alt: float) -> None:
        """Anchor for GPS conversion: +x/east, +y/north, +z/altitude."""
        self._geo_origin = (float(lat), float(lon), float(alt))

    def get_gps_data(
        self, robot_name: str, cep_m: Optional[float] = None, sensor_name: Optional[str] = None
    ) -> Dict[str, Any]:
        """GPS fix from pose + stored geo origin, with circular-error-prob
        noise (Gaussian sigma = cep_m / 1.1774; deterministic via seed).

        It is the position of the attached receiver `sensor_name`, or of the
        robot's root link without one."""
        if robot_name not in self._robots:
            raise KeyError(f"Robot not found: {robot_name}")
        position: Any
        if sensor_name is None:
            position, _, _, _ = self._body_state(self._robots[robot_name].body_name)
        else:
            sensor_id = f"{robot_name}_{sensor_name}"
            if sensor_id not in self._sensors:
                raise KeyError(f"GPS sensor not found: {sensor_id}")
            position, _ = self._sensor_pose(self._sensors[sensor_id])
        lat0, lon0, alt0 = self._geo_origin
        cep = self.CEP_DEFAULT_M if cep_m is None else float(cep_m)
        sigma = cep / 1.1774  # CEP50 = ~1.1774 sigma for 2D gaussian

        call_index = self._gps_calls.get(robot_name, 0)
        self._gps_calls[robot_name] = call_index + 1
        rng = np.random.default_rng((self._noise_seed(), call_index))

        lat = lat0 + position[1] / _M_PER_DEG_LAT
        lon = lon0 + position[0] / (_M_PER_DEG_LAT * math.cos(math.radians(lat0)))
        alt = alt0 + position[2]
        if sigma > 0:
            dx = float(rng.normal(0.0, sigma))
            dy = float(rng.normal(0.0, sigma))
            lon += dx / (_M_PER_DEG_LAT * math.cos(math.radians(lat0)))
            lat += dy / _M_PER_DEG_LAT
        return {
            "lat": float(lat),
            "lon": float(lon),
            "alt": float(alt),
            "cep_m": cep,
            "timestamp": float(self._data.time),
        }

    def _noise_seed(self) -> int:
        return DEFAULT_SEED if self._seed is None else self._seed

    def get_gravity(self) -> Tuple[float, float, float]:
        if self._model is not None:
            return tuple(float(g) for g in self._model.opt.gravity)
        return tuple(float(g) for g in self._spec.option.gravity)

    def set_timestep(self, timestep_ms: float) -> None:
        timestep_s = max(timestep_ms, 1e-4) / 1000.0
        self._spec.option.timestep = timestep_s
        if self._model is not None:
            self._model.opt.timestep = timestep_s

    def get_contacts(self) -> List[ContactInfo]:
        if self._data is None:
            return []
        contacts: List[ContactInfo] = []
        for i in range(self._data.ncon):
            c = self._data.contact[i]
            name_a = self._model.geom(c.geom1).name or f"geom_{c.geom1}"
            name_b = self._model.geom(c.geom2).name or f"geom_{c.geom2}"
            force6 = np.zeros(6)
            mujoco.mj_contactForce(self._model, self._data, i, force6)
            force_mag = float(np.linalg.norm(force6[:3]))
            contacts.append(
                ContactInfo(
                    body_a=name_a,
                    body_b=name_b,
                    position=tuple(float(v) for v in c.pos),
                    normal=tuple(float(v) for v in c.frame[:3]),
                    distance=float(c.dist),
                    force_magnitude=force_mag,
                )
            )
        return contacts

    def raycast(
        self,
        origin: Tuple[float, float, float],
        direction: Tuple[float, float, float],
        max_distance: float = 1000.0,
    ) -> Optional[Dict[str, Any]]:
        if self._data is None:
            return None
        direction_arr = np.array(direction, dtype=np.float64)
        norm = np.linalg.norm(direction_arr)
        if norm == 0:
            return None
        direction_arr = direction_arr / norm

        geomid = np.array([-1], dtype=np.int32)
        normal = np.zeros(3)
        dist = mujoco.mj_ray(
            self._model,
            self._data,
            np.array(origin, dtype=np.float64),
            direction_arr,
            None,
            1,
            -1,
            geomid,
            normal,
        )
        if dist is None or dist < 0 or dist > max_distance or geomid[0] < 0:
            return None

        hit_pos = np.array(origin) + direction_arr * dist
        body_id = self._model.geom_bodyid[geomid[0]]
        body_name = self._model.body(body_id).name

        return {
            "body_name": body_name,
            "position": tuple(float(v) for v in hit_pos),
            "normal": tuple(float(v) for v in normal),
            "distance": float(dist),
        }

    # ==================== SIMULATION CONTROL ====================

    def step(self, num_steps: int = 1) -> SimulationStep:
        if self._paused:
            raise RuntimeError("Cannot step while paused")
        if self._model is None or self._data is None:
            raise RuntimeError("No world initialized; call create_world() first")

        for _ in range(num_steps):
            self._drive_moving_targets()
            mujoco.mj_step(self._model, self._data)
            self._step_count += 1

        # mj_step's internal forward pass computes xpos/xquat/etc. from the
        # *pre-integration* qpos, so after stepping they lag qpos/qvel by one
        # step. Re-run forward kinematics so state reads below (and any
        # get_robot_state/get_object_state call after this returns) reflect
        # the just-integrated state, not a stale one.
        mujoco.mj_forward(self._model, self._data)

        robot_states = {name: self.get_robot_state(name) for name in self._robots}
        object_states = {name: self.get_object_state(name) for name in self._objects}

        return SimulationStep(
            step_count=self._step_count,
            elapsed_time_sec=float(self._data.time),
            timestep_ms=float(self._model.opt.timestep) * 1000.0,
            robot_states=robot_states,
            object_states=object_states,
            contacts=self.get_contacts(),
            sensor_data={},
        )

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    def reset(self) -> None:
        if self._model is not None and self._data is not None:
            mujoco.mj_resetData(self._model, self._data)
            for entry in self._robots.values():
                for joint in entry.targets:
                    self._restore_force_limit(entry.actuator_names[joint])
                entry.targets.clear()
            mujoco.mj_forward(self._model, self._data)
        self._step_count = 0

    def is_paused(self) -> bool:
        return self._paused

    # ==================== RENDERING & VISUALIZATION ====================

    def enable_rendering(self) -> None:
        self._rendering_enabled = True

    def disable_rendering(self) -> None:
        self._rendering_enabled = False
        self._renderer = None

    def set_camera_view(
        self,
        position: Tuple[float, float, float],
        target: Tuple[float, float, float],
        up: Tuple[float, float, float] = (0.0, 0.0, 1.0),
    ) -> None:
        cam = mujoco.MjvCamera()
        cam.type = mujoco.mjtCamera.mjCAMERA_FREE
        cam.lookat[:] = target
        offset = np.array(position) - np.array(target)
        distance = float(np.linalg.norm(offset)) or 1.0
        cam.distance = distance
        # MuJoCo's angles describe the viewing direction, from camera to target.
        cam.azimuth = float(np.degrees(np.arctan2(-offset[1], -offset[0])))
        cam.elevation = float(np.degrees(np.arctan2(-offset[2], np.linalg.norm(offset[:2]))))
        self._viewport_cam = cam

    def render_frame(self) -> Optional[bytes]:
        if not self._rendering_enabled or self._model is None or self._data is None:
            return None
        height, width = self._renderer_size
        renderer = self._new_renderer(width, height)
        try:
            if self._viewport_cam is not None:
                renderer.update_scene(self._data, camera=self._viewport_cam)
            else:
                renderer.update_scene(self._data)
            rgb = renderer.render()
            return bytes(rgb.tobytes())
        finally:
            renderer.close()

    # ==================== DOMAIN RANDOMIZATION ====================
    # These mutate the compiled MjModel's numeric arrays in place, which is
    # the standard MuJoCo technique for domain randomization (no recompile
    # needed, so simulation state is preserved).

    def randomize_lighting(
        self,
        intensity_range: Tuple[float, float],
        color_range: Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]] = None,
    ) -> None:
        if self._model is None or self._model.nlight == 0:
            return
        for i in range(self._model.nlight):
            intensity = self._rng.uniform(intensity_range[0], intensity_range[1])
            if color_range is not None:
                lo, hi = np.array(color_range[0]), np.array(color_range[1])
                color = self._rng.uniform(lo, hi)
            else:
                color = np.array([intensity, intensity, intensity])
            self._model.light_diffuse[i] = color
        self._light_override = self._model.light_diffuse.copy()

    def randomize_friction(self, object_name: str, friction_range: Tuple[float, float]) -> None:
        if self._model is None:
            return
        entry = self._objects.get(object_name) or self._robots.get(object_name)
        if entry is None:
            raise KeyError(f"Object/robot not found: {object_name}")
        frictions = []
        for gid in self._body_geoms(entry.body_name):
            mu = self._rng.uniform(friction_range[0], friction_range[1])
            self._model.geom_friction[gid, 0] = mu
            frictions.append(float(mu))
        self._friction_override[entry.body_name] = frictions

    def randomize_mass(self, object_name: str, mass_range: Tuple[float, float]) -> None:
        if self._model is None:
            return
        entry = self._objects.get(object_name) or self._robots.get(object_name)
        if entry is None:
            raise KeyError(f"Object/robot not found: {object_name}")
        bid = mujoco.mj_name2id(self._model, mujoco.mjtObj.mjOBJ_BODY, entry.body_name)
        new_mass = self._rng.uniform(mass_range[0], mass_range[1])
        old_mass = self._model.body_mass[bid]
        if old_mass > 0:
            ratio = new_mass / old_mass
            self._model.body_inertia[bid] *= ratio
        self._model.body_mass[bid] = new_mass
        self._mass_override[entry.body_name] = (
            float(new_mass),
            self._model.body_inertia[bid].copy(),
        )

    # ==================== UTILITIES & INFO ====================

    def get_simulator_type(self) -> SimulatorType:
        return SimulatorType.MUJOCO

    def get_simulation_info(self) -> Dict[str, Any]:
        info = {
            "simulator": "mujoco",
            "mujoco_version": mujoco.__version__,
            "step_count": self._step_count,
            "robot_count": len(self._robots),
            "object_count": len(self._objects),
        }
        if self._data is not None:
            info["elapsed_time_sec"] = float(self._data.time)
        if self._model is not None:
            info["body_count"] = int(self._model.nbody)
        return info

    def list_robots(self) -> List[str]:
        return list(self._robots.keys())

    def list_objects(self) -> List[str]:
        return list(self._objects.keys())

    def get_robot_info(self, robot_name: str) -> Dict[str, Any]:
        entry = self._robots.get(robot_name)
        if entry is None:
            raise KeyError(f"Robot not found: {robot_name}")
        return {
            "name": robot_name,
            "type": entry.config.robot_type.value,
            "body_name": entry.body_name,
            "joints": [j[len(f"{robot_name}_") :] for j in entry.joint_names],
            "actuated_joints": [j[len(f"{robot_name}_") :] for j in entry.actuator_names],
            "actuators": [a[len(f"{robot_name}_") :] for a in entry.all_actuators],
        }

    # ==================== ERROR HANDLING & VALIDATION ====================

    def validate_configuration(self, config: SimulatorConfig) -> bool:
        if config.timestep_ms <= 0:
            self._last_error = "timestep_ms must be positive"
            return False
        if not isinstance(config.gravity, tuple) or len(config.gravity) != 3:
            self._last_error = "gravity must be a 3-tuple"
            return False
        return True

    def get_last_error(self) -> Optional[str]:
        return self._last_error


# ==================== MODULE-LEVEL HELPERS ====================


def _joint_qpos_dim(jnt_type: int) -> int:
    """Number of qpos scalars consumed by a joint of this mjtJoint type."""
    if jnt_type == mujoco.mjtJoint.mjJNT_FREE:
        return 7
    if jnt_type == mujoco.mjtJoint.mjJNT_BALL:
        return 4
    return 1  # slide or hinge


def _joint_dof_dim(jnt_type: int) -> int:
    """Number of qvel/dof scalars consumed by a joint of this mjtJoint type."""
    if jnt_type == mujoco.mjtJoint.mjJNT_FREE:
        return 6
    if jnt_type == mujoco.mjtJoint.mjJNT_BALL:
        return 3
    return 1  # slide or hinge


def _act_slice(model: "mujoco.MjModel", aid: int) -> slice:
    """Where an actuator's activation state lives in `data.act`."""
    start = int(model.actuator_actadr[aid])
    return slice(start, start + int(model.actuator_actnum[aid])) if start >= 0 else slice(0, 0)


def _actuator_kind(model: "mujoco.MjModel", aid: int) -> Optional[str]:
    """How an actuator can track a joint position; None if it cannot."""
    if (
        model.actuator_gaintype[aid] != mujoco.mjtGain.mjGAIN_FIXED
        or model.actuator_dyntype[aid] != mujoco.mjtDyn.mjDYN_NONE
        or model.actuator_gainprm[aid, 0] == 0
        or model.actuator_gear[aid, 0] == 0
    ):
        return None
    jid = int(model.actuator_trnid[aid, 0])
    if _joint_dof_dim(model.jnt_type[jid]) != 1:  # hinge and slide only
        return None
    if model.actuator_biastype[aid] == mujoco.mjtBias.mjBIAS_NONE:
        return "motor"
    if model.actuator_biastype[aid] != mujoco.mjtBias.mjBIAS_AFFINE:
        return None
    return "position" if model.actuator_biasprm[aid, 1] < 0 else "velocity"


def _name_anonymous_elements(spec: "mujoco.MjSpec") -> None:
    """Give unnamed bodies, joints and actuators unique names.

    Names are optional in MJCF, but they are how this backend finds elements
    again after a recompile.
    """
    for kind, elements in (
        ("body", [b for b in spec.bodies if b.name != "world"]),
        ("joint", list(spec.joints)),
        ("actuator", list(spec.actuators)),
    ):
        used = {e.name for e in elements if e.name}
        for index, element in enumerate(elements):
            if element.name:
                continue
            free = kind == "joint" and element.type == mujoco.mjtJoint.mjJNT_FREE
            base = "freejoint" if free else f"{kind}_{index}"
            name, suffix = base, 1
            while name in used:
                name, suffix = f"{base}_{suffix}", suffix + 1
            element.name = name
            used.add(name)


def _servo_joint_names(spec: "mujoco.MjSpec") -> List[str]:
    """Hinge and slide joints, except those that move a deformable's vertices."""
    soft = {name for flex in spec.flexes for name in (*flex.vertbody, *flex.nodebody)}
    return [
        joint.name
        for body in spec.bodies
        if body.name not in soft
        for joint in body.joints
        if joint.type in (mujoco.mjtJoint.mjJNT_HINGE, mujoco.mjtJoint.mjJNT_SLIDE)
    ]


def _exclude_static_base_contacts(spec: "mujoco.MjSpec") -> None:
    """Stop a bolted-down base from colliding with the link mounted on it.

    MuJoCo ignores contacts between a link and its parent, except when the
    parent is welded to the world. Neighbouring links overlap at the joint by
    design, so a fixed-base arm would otherwise be jammed by its own base.
    """
    static: List[str] = []
    first_links: List[str] = []

    def rigid_group(body: Any) -> List[str]:
        names = [body.name]
        for child in body.bodies:
            if not list(child.joints):
                names += rigid_group(child)
        return names

    def walk(body: Any) -> None:
        for child in body.bodies:
            if list(child.joints):
                first_links.extend(rigid_group(child))
            else:
                static.append(child.name)
                walk(child)

    walk(spec.worldbody)
    existing = {frozenset((e.bodyname1, e.bodyname2)) for e in spec.excludes}
    for base in static:
        for link in first_links:
            if frozenset((base, link)) not in existing:
                spec.add_exclude(bodyname1=base, bodyname2=link)


def _make_primitive_spec(spec_str: str, scale: float = 1.0) -> "mujoco.MjSpec":
    """Build a `MjSpec` for a `"primitive:<shape>[:sx,sy,sz][:mass]"` string.

    Sizes are MuJoCo geom sizes: *half* lengths for a box, radius for a
    sphere, radius and half length for a capsule or cylinder.

    Examples:
        "primitive:box"                 -> 0.2x0.2x0.2 m box, 1 kg
        "primitive:sphere:0.05"         -> 0.05 m radius sphere, 1 kg
        "primitive:box:0.2,0.1,0.1:2.5" -> 0.4x0.2x0.2 m box, 2.5 kg
    """
    parts = spec_str.split(":")
    shape = parts[1] if len(parts) > 1 else "box"
    size_str = parts[2] if len(parts) > 2 else None
    mass_str = parts[3] if len(parts) > 3 else None

    mass = float(mass_str) if mass_str else 1.0

    shape_map = {
        "box": mujoco.mjtGeom.mjGEOM_BOX,
        "sphere": mujoco.mjtGeom.mjGEOM_SPHERE,
        "capsule": mujoco.mjtGeom.mjGEOM_CAPSULE,
        "cylinder": mujoco.mjtGeom.mjGEOM_CYLINDER,
    }
    if shape not in shape_map:
        raise ValueError(f"Unknown primitive shape '{shape}'. Supported: {list(shape_map)}")

    if size_str:
        size = [float(x) for x in size_str.split(",")]
    elif shape == "sphere":
        size = [0.1]
    elif shape in ("capsule", "cylinder"):
        size = [0.05, 0.1]
    else:
        size = [0.1, 0.1, 0.1]
    size = [s * scale for s in size]

    spec = mujoco.MjSpec()
    body = spec.worldbody.add_body(name="root", pos=[0, 0, 0])
    body.add_geom(
        name="geom",
        type=shape_map[shape],
        size=size,
        mass=mass,
        rgba=[0.7, 0.3, 0.3, 1.0],
    )
    return spec
