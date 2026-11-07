"""roboreco-manifest-v1: versioned, seeded scenario manifests.

Canonical world/scenario interchange contract for the robotics ecosystem.
See docs/contracts/manifest-v1.schema.json for the JSON Schema mirror.
"""

import hashlib
import json
from typing import Any, Dict, List, Literal, Optional, Union

from typing_extensions import Annotated

from pydantic import BaseModel, Field, field_validator

SCHEMA_VERSION = "roboreco-manifest-v1"

EntityRole = Literal["robot", "human", "vehicle", "obstacle", "static"]
NonRobotEntityRole = Literal["human", "vehicle", "obstacle", "static"]
SensorKind = Literal["rgb", "depth", "lidar", "thermal", "imu", "gps"]
CollisionKind = Literal["sphere", "box", "mesh"]
VisualKind = Literal["color", "mesh"]


class GeoOrigin(BaseModel):
    """ENU origin of the sim world frame in WGS84 geodetic coordinates."""

    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    altitude: float = Field(default=0.0, description="meters above sea level")


class CollisionSpec(BaseModel):
    """Collision geometry. Never derived from visual appearance."""

    kind: CollisionKind
    radius: Optional[float] = Field(None, gt=0.0, description="meters, sphere kind")
    box: Optional[List[float]] = Field(
        None, min_length=3, max_length=3, description="[dx, dy, dz] meters, box kind"
    )
    mesh_ref: Optional[str] = Field(None, description="asset path, mesh kind")


class VisualSpec(BaseModel):
    """Visual presentation only; authors may edit freely without physics impact."""

    kind: VisualKind
    color_rgba: Optional[List[float]] = Field(
        None, min_length=4, max_length=4, description="0-1 floats"
    )
    ref: Optional[str] = None


class SpawnSpec(BaseModel):
    position: List[float] = Field(..., min_length=3, max_length=3, description="meters")
    quaternion_xyzw: List[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0, 1.0], min_length=4, max_length=4
    )


class SensorMount(BaseModel):
    parent_frame: str = Field(default="robot/base")
    position: List[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0], min_length=3, max_length=3
    )
    quaternion_xyzw: List[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0, 1.0], min_length=4, max_length=4
    )


class SensorSpec(BaseModel):
    sensor_id: str = Field(..., min_length=1, max_length=64)
    sensor_type: SensorKind
    rate_hz: float = Field(..., gt=0.0, le=1000.0)
    frame_id: str = Field(..., min_length=1, max_length=128)
    mount: SensorMount = Field(default_factory=SensorMount)
    calibration: Optional[Dict[str, Any]] = Field(
        None, description="optional overrides (intrinsics, noise params)"
    )


class EntitySpec(BaseModel):
    name: str = Field(..., min_length=1, max_length=128, description="stable within scenario")
    entity_type: NonRobotEntityRole
    spawn: SpawnSpec
    collision: CollisionSpec
    visual: VisualSpec = Field(default_factory=lambda: VisualSpec(kind="color"))
    dynamic: Optional[bool] = Field(
        None, description="default: entity_type != 'static'"
    )
    goal: Optional[List[float]] = Field(
        None, min_length=3, max_length=3, description="moving agents: goal position meters"
    )

    def resolved_dynamic(self) -> bool:
        if self.dynamic is not None:
            return self.dynamic
        return self.entity_type != "static"


class RobotSpec(EntitySpec):
    entity_type: Literal["robot"] = "robot"
    sensors: List[SensorSpec] = Field(default_factory=list)


class EnvironmentSpec(BaseModel):
    weather: str = Field(default="clear")
    time_of_day: str = Field(default="noon")


class ProvenanceSpec(BaseModel):
    """Author-supplied provenance; runtime fields are added later by the sim."""

    label: Optional[str] = None
    submitted_by: Optional[str] = None
    schema_version: str = "provenance-v1"


class ScenarioManifest(BaseModel):
    """Reproducible scenario manifest (roboreco-manifest-v1)."""

    schema_version: Literal["roboreco-manifest-v1"] = SCHEMA_VERSION
    scenario_id: str = Field(..., min_length=1, max_length=128)
    world_id: str = Field(..., min_length=1, max_length=128)
    seed: int = Field(..., ge=0)
    timestep_s: float = Field(..., gt=0.0, le=0.1, description="physics step seconds")
    duration_s: float = Field(..., gt=0.0, le=3600.0)
    geo_origin: GeoOrigin = Field(default_factory=lambda: GeoOrigin(lat=0.0, lon=0.0))
    entities: List[
        Annotated[Union[RobotSpec, EntitySpec], Field(discriminator="entity_type")]
    ] = Field(..., min_length=1)
    environment: EnvironmentSpec = Field(default_factory=EnvironmentSpec)
    provenance: ProvenanceSpec = Field(default_factory=ProvenanceSpec)

    @field_validator("seed")
    @classmethod
    def _seed_fits_u64(cls, v: int) -> int:
        if v > 2**64 - 1:
            raise ValueError("seed must fit in uint64")
        return v

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ScenarioManifest":
        return cls.model_validate(data)

    @classmethod
    def from_yaml(cls, path) -> "ScenarioManifest":
        import yaml

        with open(path, "r", encoding="utf-8") as f:
            return cls.from_dict(yaml.safe_load(f))

    def to_dict(self) -> Dict[str, Any]:
        return self.model_dump(mode="python")

    def canonical_hash(self) -> str:
        payload = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()
