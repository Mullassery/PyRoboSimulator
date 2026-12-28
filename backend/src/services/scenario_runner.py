"""ScenarioRunner: builds a deterministic MuJoCo world from a roboreco-manifest-v1.

The runner owns canonical entity identity (`ent:<uuid5(seed, name)>`), tints
visuals from the manifest (presentation only), and maps collision specs onto
the MuJoCo backend's real primitive/asset spawn path. Physics is unchanged:
MuJoCoBackend remains the authoritative engine. Ground truth is derived from
MuJoCo state (never from visuals).
"""

import logging
import math
import uuid
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from src.models.manifest import EntitySpec, ScenarioManifest

logger = logging.getLogger(__name__)

_GOAL_EPS_M = 0.05


class EntityRole(Enum):
    """Whether an entity was spawned as a steerable robot or a plain object."""

    ROBOT = "robot"
    OBJECT = "object"


def entity_uuid(manifest_seed: int, name: str) -> str:
    """Stable entity id: `ent:<uuid5>` keyed by seed and manifest name."""
    return "ent:" + str(uuid.uuid5(uuid.UUID(int=manifest_seed), name))


def _collision_model_path(entity: EntitySpec) -> str:
    """Translate a manifest collision spec into a MuJoCo backend model path."""
    c = entity.collision
    if c.kind == "sphere":
        if c.radius is None:
            raise ValueError(f"entity {entity.name}: sphere collision requires radius")
        return f"primitive:sphere:{c.radius}"
    if c.kind == "box":
        if c.box is None:
            raise ValueError(f"entity {entity.name}: box collision requires box size")
        # the manifest gives full edge lengths; primitives take half lengths
        return "primitive:box:" + ",".join(repr(edge / 2.0) for edge in c.box)
    if c.kind == "mesh":
        if not c.mesh_ref:
            raise ValueError(f"entity {entity.name}: mesh collision requires mesh_ref")
        return c.mesh_ref
    raise ValueError(f"entity {entity.name}: unsupported collision kind {c.kind!r}")


def confine_assets(manifest: ScenarioManifest, asset_dir: Optional[str]) -> ScenarioManifest:
    """A copy of a manifest whose mesh files all come from one folder.

    For manifests from someone who must not choose which files the server
    opens. ``mesh_ref`` is taken as relative to ``asset_dir``.

    Raises:
        ValueError: If a mesh is not a file in the folder, or there is none
    """
    manifest = manifest.model_copy(deep=True)
    root = Path(asset_dir).resolve() if asset_dir else None
    for entity in manifest.entities:
        ref = entity.collision.mesh_ref
        if entity.collision.kind != "mesh" or ref is None:
            continue
        if root is None:
            raise ValueError(f"entity {entity.name}: this server has no asset folder (ASSET_DIR)")
        try:
            path = (root / ref).resolve()  # follows links, so none lead outside
            found = path.is_relative_to(root) and path.is_file()
        except (OSError, ValueError):
            found = False
        if not found:
            raise ValueError(f"entity {entity.name}: no asset {ref!r}")
        entity.collision.mesh_ref = str(path)
    return manifest


def _collision_block(entity: EntitySpec) -> dict[str, Any]:
    c = entity.collision
    if c.kind == "sphere":
        return {"kind": "sphere", "radius": c.radius, "mesh_ref": c.mesh_ref}
    if c.kind == "box":
        return {"kind": "box", "radius": None, "box": list(c.box), "mesh_ref": c.mesh_ref}
    return {"kind": c.kind, "radius": None, "mesh_ref": c.mesh_ref}


def _quat_to_mat(qv: Any) -> list[list[float]]:
    x, y, z, w = qv
    return [
        [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
    ]


class ScenarioRunner:
    """Deterministic manifest→MuJoCo scenario builder and stepping loop."""

    def __init__(self, manifest: ScenarioManifest, backend: Any) -> None:
        self._manifest = manifest
        self._backend = backend
        self._entity_roles: dict[str, EntityRole] = {}
        self.entity_ids: dict[str, str] = {}
        self.visual: dict[str, dict[str, Any]] = {}
        self._seq = 0
        self._pending_events: list = []
        self._entity_events = None
        self._reached: set = set()
        self._entity_cache: dict[str, dict[str, Any]] = {}
        self._last_states: dict[str, Any] = {}
        self._robot_sensors: list[Any] = []
        self._calibrations: dict[str, dict[str, Any]] = {}

    # ---------------- construction ----------------

    @classmethod
    def from_manifest(
        cls, manifest: ScenarioManifest, mujoco_backend_cls: Any = None
    ) -> "ScenarioRunner":
        if mujoco_backend_cls is None:
            from src.simulators.mujoco_backend import MuJoCoBackend as mujoco_backend_cls

        backend = mujoco_backend_cls(seed=manifest.seed)
        runner = cls(manifest, backend)

        from src.simulators.backend_interface import (
            PhysicsEngineType,
            RenderingBackend,
            SimulatorConfig,
            SimulatorType,
        )

        config = SimulatorConfig(
            simulator_type=SimulatorType.MUJOCO,
            physics_engine=PhysicsEngineType.MUJOCO_PHYSICS,
            rendering_backend=RenderingBackend.HEADLESS,
            headless_mode=True,
            timestep_ms=manifest.timestep_s * 1000.0,
            seed=manifest.seed,
        )
        backend.initialize(config)
        set_geo = getattr(backend, "set_geo_origin", None)
        if set_geo is not None:
            set_geo(
                lat=float(manifest.geo_origin.lat),
                lon=float(manifest.geo_origin.lon),
                alt=float(manifest.geo_origin.altitude),
            )
        for entity in manifest.entities:
            runner._spawn_entity(entity)
        return runner

    def _spawn_entity(self, entity: EntitySpec) -> None:
        eid = entity_uuid(self._manifest.seed, entity.name)
        if eid in set(self.entity_ids.values()):
            raise ValueError(f"duplicate entity id collision for {entity.name}")
        position = tuple(entity.spawn.position)
        rotation = tuple(entity.spawn.quaternion_xyzw)
        model_path = _collision_model_path(entity)
        role = EntityRole.ROBOT if entity.entity_type == "robot" else EntityRole.OBJECT

        if role is EntityRole.ROBOT:
            from src.simulators.backend_interface import RobotConfig, RobotType

            cfg = RobotConfig(
                name=entity.name,
                robot_type=RobotType.CUSTOM,
                model_path=model_path,
                position=position,
                rotation=rotation,
                fixed_base=False,
            )
            self._backend.spawn_robot(cfg)
        else:
            self._backend.spawn_object(
                name=entity.name,
                model_path=model_path,
                position=position,
                rotation=rotation,
                metadata={
                    "static": not entity.resolved_dynamic(),
                    "entity_id": eid,
                    "entity_type": entity.entity_type,
                },
            )
        self.entity_ids[entity.name] = eid
        self._entity_roles[entity.name] = role
        self.visual[entity.name] = entity.visual.model_dump(mode="python")
        if role is EntityRole.ROBOT:
            self._attach_manifest_sensors(entity.name, entity)
        self._pending_events.append(
            {
                "kind": "entity_added",
                "entity_ids": [eid],
                "ts_sim_s": 0.0,
                "seq": self._seq,
                "data": {},
            }
        )

    # ---------------- sensors: attach / calibration ----------------

    def _attach_manifest_sensors(self, robot_name: str, entity: EntitySpec) -> None:
        if not getattr(entity, "sensors", None):
            return
        from src.simulators.backend_interface import (
            CameraConfig,
            IMUConfig,
            LidarConfig,
            SensorType,
        )

        type_map = {
            "rgb": SensorType.RGB_CAMERA,
            "depth": SensorType.DEPTH_CAMERA,
            "thermal": SensorType.THERMAL_CAMERA,
            "lidar": SensorType.LIDAR,
            "imu": SensorType.IMU,
            "gps": SensorType.GPS,
        }
        for spec in entity.sensors:
            kind = spec.sensor_type
            cal_over = spec.calibration or {}
            mount = spec.mount
            if kind in ("rgb", "depth", "thermal"):
                cfg = CameraConfig(
                    name=spec.sensor_id,
                    sensor_type=type_map[kind],
                    parent_link=mount.parent_frame,
                    position=tuple(mount.position),
                    rotation=tuple(mount.quaternion_xyzw),
                    width=int(cal_over.get("width", 640)),
                    height=int(cal_over.get("height", 480)),
                    fov=float(cal_over.get("fov", 90.0)),
                )
            elif kind == "lidar":
                cfg = LidarConfig(
                    name=spec.sensor_id,
                    sensor_type=SensorType.LIDAR,
                    parent_link=mount.parent_frame,
                    position=tuple(mount.position),
                    rotation=tuple(mount.quaternion_xyzw),
                )
            elif kind == "imu":
                cfg = IMUConfig(
                    name=spec.sensor_id,
                    sensor_type=SensorType.IMU,
                    parent_link=mount.parent_frame,
                    position=tuple(mount.position),
                    rotation=tuple(mount.quaternion_xyzw),
                )
            elif kind == "gps":
                from src.simulators.backend_interface import SensorConfig

                cfg = SensorConfig(
                    name=spec.sensor_id,
                    sensor_type=type_map[kind],
                    parent_link=mount.parent_frame,
                    position=tuple(mount.position),
                    rotation=tuple(mount.quaternion_xyzw),
                )
            else:
                continue
            self._backend.attach_sensor(robot_name, cfg)
            self._robot_sensors.append((robot_name, spec))
            self._build_calibration_block(robot_name, spec)

    @staticmethod
    def sensor_key(robot_name: str, sensor_id: str) -> str:
        """Fleet-unique sensor key: two robots may both carry ``rgb_front``."""
        return f"{robot_name}/{sensor_id}"

    def _build_calibration_block(self, robot_name: str, spec: Any) -> None:
        cal_over = spec.calibration or {}
        block = {
            "calibration_id": f"cal:{self.sensor_key(robot_name, spec.sensor_id)}",
            "robot_name": robot_name,
            "sensor_id": spec.sensor_id,
            "sensor_type": spec.sensor_type,
            "frame_id": spec.frame_id,
            "parent_frame": spec.mount.parent_frame,
            "extrinsics": {
                "quaternion_xyzw": list(spec.mount.quaternion_xyzw),
                "t": list(spec.mount.position),
            },
        }
        if spec.sensor_type in ("rgb", "depth", "thermal"):
            width = int(cal_over.get("width", 640))
            height = int(cal_over.get("height", 480))
            fov = float(cal_over.get("fov", 90.0))
            f = 0.5 * height / math.tan(math.radians(fov) / 2)
            block["intrinsics"] = {
                "fx": f,
                "fy": f,
                "cx": width / 2.0,
                "cy": height / 2.0,
                "width": width,
                "height": height,
                "fov_deg": fov,
            }
            block["noise"] = cal_over.get("noise", {"model": "none", "params": {}})
        self._calibrations[self.sensor_key(robot_name, spec.sensor_id)] = block

    def calibrations(self) -> dict[str, dict[str, Any]]:
        """Calibration blocks keyed ``<robot>/<sensor_id>``.

        A bare ``<sensor_id>`` alias is kept when exactly one robot carries
        that sensor (single-robot callers keep working); ambiguous names get
        no alias rather than silently resolving to the wrong robot.
        """
        out = {k: dict(v) for k, v in self._calibrations.items()}
        by_sensor: dict[str, list[str]] = {}
        for key, block in self._calibrations.items():
            by_sensor.setdefault(block["sensor_id"], []).append(key)
        for sensor_id, keys in by_sensor.items():
            if len(keys) == 1 and sensor_id not in out:
                out[sensor_id] = dict(self._calibrations[keys[0]])
        return out

    # ---------------- state access ----------------

    def state_of(self, name: str) -> Any:
        role = self._entity_roles.get(name)
        if role is None:
            raise KeyError(name)
        if role is EntityRole.ROBOT:
            return self._backend.get_robot_state(name)
        return self._backend.get_object_state(name)

    # ---------------- world-state emission (worldstate-v1) ----------------

    def build_world_state(self) -> dict[str, Any]:
        """Emit the canonical `worldstate-v1` snapshot for the current step."""
        for name, role in self._entity_roles.items():
            st = (
                self._backend.get_robot_state(name)
                if role is EntityRole.ROBOT
                else self._backend.get_object_state(name)
            )
            self._entity_cache[name] = {
                "position": [float(v) for v in st.position],
                # backend state quaternions are already xyzw
                "quaternion_xyzw": [float(v) for v in st.rotation],
                "linear_velocity": [float(v) for v in st.linear_velocity],
            }
            self._last_states[name] = st

        events = self._take_pending_events()
        state = {
            "schema_version": "worldstate-v1",
            "scenario_id": self._manifest.scenario_id,
            "world_id": self._manifest.world_id,
            "sim_time_s": self._current_time_s(),
            "seq": self._seq,
            "clock_domain": "sim",
            "frame": "world",
            "entities": self._entity_blocks(),
            "events": events,
        }
        self._seq += 1
        return state

    def _current_time_s(self) -> float:
        for st in self._last_states.values():
            ts = getattr(st, "timestamp", None)
            if ts is not None:
                return float(ts)
        return 0.0

    def _entity_blocks(self) -> list[dict[str, Any]]:
        entity_by_name = {e.name: e for e in self._manifest.entities}
        blocks = []
        for name, eid in self.entity_ids.items():
            e = entity_by_name[name]
            st = self._entity_cache[name]
            blocks.append(
                {
                    "entity_id": eid,
                    "name": name,
                    "entity_type": e.entity_type,
                    "pose": {
                        "position": st["position"],
                        "quaternion_xyzw": st["quaternion_xyzw"],
                        "frame": "world",
                    },
                    "collision": _collision_block(e),
                    "visual_ref": {
                        "kind": e.visual.kind,
                        "ref": e.visual.ref,
                        "color_rgba": e.visual.color_rgba,
                    },
                    "dynamic": {
                        "linear_velocity": st["linear_velocity"],
                        "state": "moving" if e.resolved_dynamic() else "static",
                    },
                }
            )
        return blocks

    def _take_pending_events(self) -> list[dict[str, Any]]:
        events = list(self._pending_events)
        self._pending_events.clear()
        if self._entity_events is not None:
            events.extend(self._entity_events)
            self._entity_events = None
        events.extend(self._contact_events())
        events.extend(self._goal_events())
        return events

    def _contact_events(self) -> list[dict[str, Any]]:
        name_map = self._contact_name_maps()
        out: list[dict[str, Any]] = []
        seen = set()
        for c in self._backend.get_contacts():
            names = (name_map.get(c.body_a), name_map.get(c.body_b))
            if None in names:
                continue
            key = tuple(names)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "kind": "collision",
                    "entity_ids": list(names),
                    "ts_sim_s": self._current_time_s(),
                    "seq": self._seq,
                    "data": {
                        "position": list(c.position),
                        "force_magnitude": c.force_magnitude,
                    },
                }
            )
        return out

    def _goal_events(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name in list(self._entity_cache):
            e = self._name_entity(name)
            if e is None or e.goal is None:
                continue
            if name in self._reached:
                continue
            pos = self._entity_cache[name]["position"]
            d = (pos[0] - e.goal[0]) ** 2 + (pos[1] - e.goal[1]) ** 2 + (pos[2] - e.goal[2]) ** 2
            if d <= _GOAL_EPS_M**2:
                self._reached.add(name)
                out.append(
                    {
                        "kind": "goal_reached",
                        "entity_ids": [self.entity_ids[name]],
                        "ts_sim_s": self._current_time_s(),
                        "seq": self._seq,
                        "data": {"goal": list(e.goal)},
                    }
                )
        return out

    def _name_entity(self, name: str) -> Any:
        for e in self._manifest.entities:
            if e.name == name:
                return e
        return None

    def _contact_name_maps(self) -> dict[str, str]:
        """Map both body names and geom names (what contacts report) to entity ids."""
        body_to_entity: dict[str, str] = {}
        for name, role in self._entity_roles.items():
            if role is EntityRole.ROBOT:
                entry = getattr(self._backend, "_robots", {}).get(name)
            else:
                entry = getattr(self._backend, "_objects", {}).get(name)
            if entry is None:
                continue
            body_to_entity[entry.body_name] = self.entity_ids[name]

        out = dict(body_to_entity)
        model = getattr(self._backend, "_model", None)
        if model is not None:
            import mujoco as _mj

            for gid in range(model.ngeom):
                bid = int(model.geom_bodyid[gid])
                gname = _mj.mj_id2name(model, _mj.mjtObj.mjOBJ_GEOM, gid)
                bname = _mj.mj_id2name(model, _mj.mjtObj.mjOBJ_BODY, bid)
                eid = body_to_entity.get(bname) or (body_to_entity.get(gname) if gname else None)
                if eid and gname:
                    out[gname] = eid
        return out

    def emit_entity_added(self, name: str) -> None:
        self._push_event("entity_added", [self.entity_ids[name]], {})

    # ---------------- simulation stepping ----------------

    def step(self, num_steps: int = 1) -> Any:
        return self._backend.step(num_steps)

    # ---------------- runtime mutation (env-change events) ----------------

    def add_entity(self, spec: EntitySpec) -> str:
        """Spawn an entity mid-run and emit entity_added + env_changed."""
        for existing in self._manifest.entities:
            if existing.name == spec.name:
                raise ValueError(f"entity {spec.name}: already present")
        eid = entity_uuid(self._manifest.seed, spec.name)
        model_path = _collision_model_path(spec)
        role = EntityRole.ROBOT if spec.entity_type == "robot" else EntityRole.OBJECT
        if role is EntityRole.ROBOT:
            from src.simulators.backend_interface import RobotConfig, RobotType

            cfg = RobotConfig(
                name=spec.name,
                robot_type=RobotType.CUSTOM,
                model_path=model_path,
                position=tuple(spec.spawn.position),
                rotation=tuple(spec.spawn.quaternion_xyzw),
                fixed_base=False,
            )
            self._backend.spawn_robot(cfg)
        else:
            self._backend.spawn_object(
                name=spec.name,
                model_path=model_path,
                position=tuple(spec.spawn.position),
                rotation=tuple(spec.spawn.quaternion_xyzw),
                metadata={
                    "static": not spec.resolved_dynamic(),
                    "entity_id": eid,
                    "entity_type": spec.entity_type,
                },
            )
        self.entity_ids[spec.name] = eid
        self._entity_roles[spec.name] = role
        self.visual[spec.name] = spec.visual.model_dump(mode="python")
        if role is EntityRole.ROBOT:
            self._attach_manifest_sensors(spec.name, spec)
        self._manifest.entities.append(spec)
        self._push_event("entity_added", [eid], {"name": spec.name})
        self._push_event("env_changed", [eid], {"action": "added", "name": spec.name})
        return eid

    def remove_entity(self, name: str) -> None:
        """Remove an entity mid-run and emit entity_removed + env_changed."""
        if name not in self._entity_roles:
            raise KeyError(name)
        role = self._entity_roles.pop(name)
        eid = self.entity_ids.pop(name)
        self.visual.pop(name, None)
        self._entity_cache.pop(name, None)
        self._last_states.pop(name, None)
        self._reached.discard(name)
        if role is EntityRole.ROBOT:
            self._backend.remove_robot(name)
        else:
            self._backend.remove_object(name)
        self._manifest.entities = [e for e in self._manifest.entities if e.name != name]
        self._push_event("entity_removed", [eid], {"name": name})
        self._push_event("env_changed", [eid], {"action": "removed", "name": name})

    def _push_event(self, kind: str, entity_ids: list, data: dict[str, Any]) -> None:
        self._entity_events = self._entity_events or []
        self._entity_events.append(
            {
                "kind": kind,
                "entity_ids": entity_ids,
                "ts_sim_s": self._current_time_s(),
                "seq": self._seq,
                "data": data,
            }
        )

    # ---------------- recording (roboreco-v1) ----------------

    def record_step(
        self,
        recorder: Any,
        ts_ns: int | None = None,
        world_state: dict[str, Any] | None = None,
        sensors: bool = True,
    ) -> dict[str, Any]:
        """Write one step's full roboreco-v1 channel set.

        World state + events every step, ground truth per entity every step,
        and each manifest sensor at its own ``rate_hz`` (so a 30 Hz camera on
        a 500 Hz physics loop is recorded ~every 17th step). Every producer
        (session API, examples, scripts) uses this so recordings handed to
        PyRoboFrames / pyroboreplay always carry the same channels.

        ``ts_ns`` defaults to the recorder's epoch-anchored log time for the
        step's sim time. Returns the world-state dict that was recorded.
        """
        ws = world_state if world_state is not None else self.build_world_state()
        if ts_ns is None:
            ts_ns = recorder.log_time_ns(ws["sim_time_s"])
        recorder.record_world_state(ws, ts_ns)
        recorder.record_events(ws["events"], ts_ns)
        gt = self.ground_truth()
        for name, eid in self.entity_ids.items():
            if eid in gt:
                recorder.record_gt(name, gt[eid], ts_ns)
        if sensors:
            self._record_due_sensors(recorder, ts_ns, float(ws["sim_time_s"]))
        return ws

    def _record_due_sensors(self, recorder: Any, ts_ns: int, sim_time_s: float) -> None:
        if not hasattr(self, "_sensor_next_due"):
            self._sensor_next_due: dict[str, float] = {}
            if self._camera_sensors() and hasattr(self._backend, "enable_rendering"):
                self._backend.enable_rendering()
        eps = 1e-9
        for robot_name, spec in self._robot_sensors:
            key = self.sensor_key(robot_name, spec.sensor_id)
            due = self._sensor_next_due.get(key, sim_time_s)
            if sim_time_s + eps < due:
                continue
            rate = float(getattr(spec, "rate_hz", 0.0) or 0.0)
            self._sensor_next_due[key] = due + (1.0 / rate if rate > 0 else 0.0)
            try:
                data = self._backend.get_sensor_data(robot_name, spec.sensor_id)
            except Exception as exc:  # noqa: BLE001 - e.g. no GL context headless
                logger.warning("sensor %s not recorded: %s", key, exc)
                continue
            recorder.record_sensor(key, data, ts_ns, robot_id=self.entity_ids.get(robot_name))

    # ---------------- ground truth ----------------

    def _camera_world_pose(self, robot_name: str, spec: Any) -> Any:
        import mujoco as _mj

        sensor_id = f"{robot_name}_{spec.sensor_id}"
        entry = getattr(self._backend, "_sensors", {}).get(sensor_id)
        cam_name = entry.camera_name if entry else None
        model = self._backend._model
        data = self._backend._data
        cam_id = _mj.mj_name2id(model, _mj.mjtObj.mjOBJ_CAMERA, cam_name)
        pos = tuple(float(v) for v in data.cam_xpos[cam_id])
        mat = data.cam_xmat[cam_id].reshape(3, 3)
        return pos, [[float(mat[i][j]) for j in range(3)] for i in range(3)]

    def _camera_sensors(self) -> Any:
        return [
            (rn, spec)
            for (rn, spec) in self._robot_sensors
            if spec.sensor_type in ("rgb", "depth", "thermal")
        ]

    def _half_extents(self, entity: EntitySpec) -> Any:
        c = entity.collision
        if c.kind == "sphere" and c.radius:
            r = float(c.radius)
            return [r, r, r]
        if c.kind == "box" and c.box:
            return [b / 2.0 for b in c.box]
        return None

    def _project_bbox(
        self, world_Rcam: Any, cam_pos: Any, pose: Any, half_extents: Any, intr: Any
    ) -> Any:
        """Project oriented-box corners into image pixels (MuJoCo cam frame).

        MuJoCo camera: looks down local -z, x right, y up.
        """
        fx = fy = intr["fy"]
        cx, cy = intr["cx"], intr["cy"]
        Re = _quat_to_mat(pose["quaternion_xyzw"])
        pos = pose["position"]
        us: list[float] = []
        vs: list[float] = []
        corners = []
        he = half_extents
        for sx in (-1, 1):
            for sy in (-1, 1):
                for sz in (-1, 1):
                    corners.append((sx * he[0], sy * he[1], sz * he[2]))
        for corner in corners:
            pw = [
                pos[k] + Re[i][0] * corner[0] + Re[i][1] * corner[1] + Re[i][2] * corner[2]
                for i, k in enumerate((0, 1, 2))
            ]
            d = [pw[k] - cam_pos[k] for k in range(3)]
            pl = [
                world_Rcam[0][0] * d[0] + world_Rcam[1][0] * d[1] + world_Rcam[2][0] * d[2],
                world_Rcam[0][1] * d[0] + world_Rcam[1][1] * d[1] + world_Rcam[2][1] * d[2],
                world_Rcam[0][2] * d[0] + world_Rcam[1][2] * d[1] + world_Rcam[2][2] * d[2],
            ]
            lz = -pl[2]
            if lz <= 0:
                return None
            us.append(fx * pl[0] / lz + cx)
            vs.append(cy - fy * pl[1] / lz)
        return us, vs

    @staticmethod
    def _project_sphere(
        world_Rcam: Any, cam_pos: Any, center: Any, radius: float, intr: Any
    ) -> Any:
        """Exact image extent of a sphere (its corners would overstate it)."""
        d = [center[k] - cam_pos[k] for k in range(3)]
        x, y, z = (sum(world_Rcam[k][axis] * d[k] for k in range(3)) for axis in range(3))
        depth = -z
        if depth <= radius:
            return None

        def extent(offset: float) -> Any:
            middle = math.atan2(offset, depth)
            spread = math.asin(radius / math.hypot(offset, depth))
            return math.tan(middle - spread), math.tan(middle + spread)

        us = [intr["cx"] + intr["fx"] * v for v in extent(x)]
        vs = [intr["cy"] - intr["fy"] * v for v in extent(y)]
        return us, vs

    def ground_truth(self) -> dict[str, dict[str, Any]]:
        """Entity poses + per-camera 2D bbox ground truth, from MuJoCo state only."""
        for name in self.entity_ids:
            role = self._entity_roles[name]
            st = (
                self._backend.get_robot_state(name)
                if role is EntityRole.ROBOT
                else self._backend.get_object_state(name)
            )
            self._entity_cache[name] = {
                "position": [float(v) for v in st.position],
                "quaternion_xyzw": [float(v) for v in st.rotation],
            }

        cams = []
        for robot_name, spec in self._camera_sensors():
            cam_pos, R = self._camera_world_pose(robot_name, spec)
            cams.append((robot_name, spec, R, cam_pos))

        entity_by_name = {e.name: e for e in self._manifest.entities}
        out: dict[str, dict[str, Any]] = {}
        for name in self.entity_ids:
            eid = self.entity_ids[name]
            pose = self._entity_cache[name]
            half = self._half_extents(entity_by_name[name])
            bbox: dict[str, Any] = {}
            for robot_name, spec, R, cam_pos in cams:
                key = f"{self.entity_ids[robot_name]}/{spec.sensor_id}"
                if half is None:
                    bbox[key] = None
                    continue
                intr = self._calibrations[self.sensor_key(robot_name, spec.sensor_id)]["intrinsics"]
                if entity_by_name[name].collision.kind == "sphere":
                    proj = self._project_sphere(R, cam_pos, pose["position"], half[0], intr)
                else:
                    proj = self._project_bbox(R, cam_pos, pose, half, intr)
                if proj is None:
                    bbox[key] = None
                    continue
                us, vs = proj
                span = max(max(us) - min(us), max(vs) - min(vs))
                if span < 1.0:
                    bbox[key] = None
                    continue
                bbox[key] = [
                    float(min(us)),
                    float(min(vs)),
                    float(max(us)),
                    float(max(vs)),
                ]
            out[eid] = {
                "position3d": list(pose["position"]),
                "quaternion_xyzw": list(pose["quaternion_xyzw"]),
                "bbox2d": bbox,
                "sim_time_s": self._current_time_s(),
            }
        return out
