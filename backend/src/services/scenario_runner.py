"""ScenarioRunner: builds a deterministic MuJoCo world from a roboreco-manifest-v1.

The runner owns canonical entity identity (`ent:<uuid5(seed, name)>`) and maps
manifest collision specs onto the MuJoCo backend's real primitive/asset spawn
path. Physics is unchanged: MuJoCoBackend remains the authoritative engine.
"""

import logging
import uuid
from enum import Enum
from typing import Any, Dict, Optional, Tuple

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

    # ---------------- world-state/state access ----------------

    def state_of(self, name: str):
        role = self._entity_roles.get(name)
        if role is None:
            raise KeyError(name)
        if role is EntityRole.ROBOT:
            return self._backend.get_robot_state(name)
        return self._backend.get_object_state(name)

    # ---------------- simulation stepping ----------------

    def step(self, num_steps: int = 1):
        return self._backend.step(num_steps)
