"""ScenarioRunner: builds a deterministic MuJoCo world from a roboreco-manifest-v1.

The runner owns canonical entity identity (`ent:<uuid5(seed, name)>`) and maps
manifest collision specs onto the MuJoCo backend's real primitive/asset spawn
path. Physics is unchanged: MuJoCoBackend remains the authoritative engine.
"""

import logging
import uuid
from enum import Enum
from typing import Any, Dict, List, Optional

from src.models.manifest import ScenarioManifest

logger = logging.getLogger(__name__)

class EntityRole(Enum):
    """Whether an entity was spawned as a steerable robot or a plain object."""

    ROBOT = "robot"
    OBJECT = "object"


def entity_uuid(manifest_seed: int, name: str) -> str:
    """Stable entity id: `ent:<uuid5>` keyed by seed and manifest name."""
    return "ent:" + str(uuid.uuid5(uuid.UUID(int=manifest_seed), name))


def _collision_model_path(entity) -> str:
    """Translate a manifest collision spec into a MuJoCo backend model path."""
    c = entity.collision
    if c.kind == "sphere":
        if c.radius is None:
            raise ValueError(f"entity {entity.name}: sphere collision requires radius")
        return f"primitive:sphere:{c.radius}"
    if c.kind == "box":
        if c.box is None:
            raise ValueError(f"entity {entity.name}: box collision requires box size")
        return f"primitive:box:{c.box[0]:.6f},{c.box[1]:.6f},{c.box[2]:.6f}"
    if c.kind == "mesh":
        if not c.mesh_ref:
            raise ValueError(f"entity {entity.name}: mesh collision requires mesh_ref")
        return c.mesh_ref
    raise ValueError(f"entity {entity.name}: unsupported collision kind {c.kind!r}")


class ScenarioRunner:
    """Deterministic manifest→MuJoCo scenario builder and stepping loop."""

    def __init__(self, manifest: ScenarioManifest, backend) -> None:
        self._manifest = manifest
        self._backend = backend
        self._entity_roles: Dict[str, EntityRole] = {}
        self.entity_ids: Dict[str, str] = {}
        self.visual: Dict[str, Dict[str, Any]] = {}
        self._seq = 0
        self._pending_events: list = []
        self._entity_events = None
        self._reached: set = set()
        self._entity_cache: Dict[str, Dict[str, Any]] = {}
        self._last_states: Dict[str, Any] = {}

    # ---------------- construction ----------------

    @classmethod
    def from_manifest(
        cls, manifest: ScenarioManifest, mujoco_backend_cls=None
    ) -> "ScenarioRunner":
        if mujoco_backend_cls is None:
            from src.simulators.mujoco_backend import MuJoCoBackend as mujoco_backend_cls  # noqa: N813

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
        runner = cls(manifest, backend)
        runner._backend_initialize(config)
        for entity in manifest.entities:
            runner._spawn_entity(entity)
        return runner

    def _backend_initialize(self, config) -> None:
        self._backend.initialize(config)

    def _spawn_entity(self, entity) -> None:
        mid = self._manifest.seed
        eid = entity_uuid(mid, entity.name)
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
        self._pending_events.append(
            {
                "kind": "entity_added",
                "entity_ids": [eid],
                "ts_sim_s": 0.0,
                "seq": self._seq,
                "data": {},
            }
        )

    # ---------------- world-state/state access ----------------

    def state_of(self, name: str):
        role = self._entity_roles.get(name)
        if role is None:
            raise KeyError(name)
        if role is EntityRole.ROBOT:
            return self._backend.get_robot_state(name)
        return self._backend.get_object_state(name)

    # ---------------- simulation stepping ----------------

    # ---------------- world-state emission (worldstate-v1) ----------------

    def build_world_state(self) -> Dict[str, Any]:
        """Emit the canonical `worldstate-v1` snapshot for the current step."""
        for name, role in self._entity_roles.items():
            if role is EntityRole.ROBOT:
                s = self._backend.get_robot_state(name)
            else:
                s = self._backend.get_object_state(name)
            self._entity_cache[name] = {
                "position": [float(v) for v in s.position],
                # backend state quaternions are already xyzw
                "quaternion_xyzw": [float(v) for v in s.rotation],
                "linear_velocity": [float(v) for v in s.linear_velocity],
            }
            self._last_states[name] = s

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

    def _entity_blocks(self):
        entity_by_name = {e.name: e for e in self._manifest.entities}
        blocks = []
        for name, eid in self.entity_ids.items():
            e = entity_by_name[name]
            st = self._entity_cache[name]
            blocks.append(
                {
                    "entity_id": eid,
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

    def _take_pending_events(self):
        events = self._pending_events
        self._pending_events = []
        if self._entity_events is not None:
            events.extend(self._entity_events)
            self._entity_events = None
        events.extend(self._contact_events())
        events.extend(self._goal_events())
        return events

    def _contact_events(self):
        name_map = self._contact_name_maps()
        out = []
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

    def _goal_events(self):
        out = []
        for name in list(self._entity_cache):
            e = self._name_entity(self._manifest, name)
            if e is None or e.goal is None:
                continue
            key = name
            if key in self._reached:
                continue
            pos = self._entity_cache[name]["position"]
            d = (pos[0] - e.goal[0]) ** 2 + (pos[1] - e.goal[1]) ** 2 + (
                pos[2] - e.goal[2]
            ) ** 2
            if d <= _GOAL_EPS_M**2:
                self._reached.add(key)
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

    @staticmethod
    def _name_entity(manifest, name):
        for e in manifest.entities:
            if e.name == name:
                return e
        return None

    def _contact_name_maps(self):
        """Map both body names and geom names (what contacts report) to entity ids."""
        body_to_entity = {}
        for name, role in self._entity_roles.items():
            if role is EntityRole.ROBOT:
                entry = getattr(self._backend, "_robots", {}).get(name)
            else:
                entry = getattr(self._backend, "_objects", {}).get(name)
            if entry is None:
                continue
            body_to_entity[entry.body_name] = self.entity_ids[name]

        model = getattr(self._backend, "_model", None)
        out = dict(body_to_entity)
        if model is not None:
            import mujoco as _mj

            for gid in range(model.ngeom):
                bid = int(model.geom_bodyid[gid])
                gname = _mj.mj_id2name(model, _mj.mjtObj.mjOBJ_GEOM, gid)
                bname = _mj.mj_id2name(model, _mj.mjtObj.mjOBJ_BODY, bid)
                eid = None
                if bname in body_to_entity:
                    eid = body_to_entity[bname]
                elif gname and gname in body_to_entity:
                    eid = body_to_entity[gname]
                if eid and gname:
                    out[gname] = eid
        return out

    def emit_entity_added(self, name: str) -> None:
        self._entity_events = self._entity_events or []
        self._entity_events.append(
            {
                "kind": "entity_added",
                "entity_ids": [self.entity_ids[name]],
                "ts_sim_s": self._current_time_s(),
                "seq": self._seq,
                "data": {},
            }
        )

    def step(self, num_steps: int = 1):
        return self._backend.step(num_steps)


_GOAL_EPS_M = 0.05


def _collision_block(entity) -> Dict[str, Any]:
    c = entity.collision
    if c.kind == "sphere":
        return {"kind": "sphere", "radius": c.radius, "mesh_ref": c.mesh_ref}
    if c.kind == "box":
        return {"kind": "box", "radius": None, "box": list(c.box), "mesh_ref": c.mesh_ref}
    return {"kind": c.kind, "radius": None, "mesh_ref": c.mesh_ref}
