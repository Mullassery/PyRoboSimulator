"""roboreco-manifest-v1: versioned, seeded scenario manifests.

Canonical world/scenario interchange contract for the robotics ecosystem.
See docs/contracts/manifest-v1.schema.json for the JSON Schema mirror.
"""

import hashlib
import json
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing_extensions import Annotated

SCHEMA_VERSION = "roboreco-manifest-v1"

EntityRole = Literal["robot", "human", "vehicle", "obstacle", "static"]
NonRobotEntityRole = Literal["human", "vehicle", "obstacle", "static"]
SensorKind = Literal["rgb", "depth", "lidar", "thermal", "imu", "gps"]
CollisionKind = Literal["sphere", "box", "mesh"]
VisualKind = Literal["color", "mesh"]


class _StrictModel(BaseModel):
    """Refuses unknown fields: ignoring a misspelled one would change the scenario."""

    model_config = ConfigDict(extra="forbid")


class GeoOrigin(_StrictModel):
    """ENU origin of the sim world frame in WGS84 geodetic coordinates."""

    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    altitude: float = Field(default=0.0, description="meters above sea level")


class CollisionSpec(_StrictModel):
    """Collision geometry. Never derived from visual appearance."""

    kind: CollisionKind
    radius: Optional[float] = Field(None, gt=0.0, description="meters, sphere kind")
    box: Optional[List[float]] = Field(
        None, min_length=3, max_length=3, description="[dx, dy, dz] meters, box kind"
    )
    mesh_ref: Optional[str] = Field(
        None, description="asset path, mesh kind; relative to ASSET_DIR in the API"
    )


class VisualSpec(_StrictModel):
    """Visual presentation only; authors may edit freely without physics impact."""

    kind: VisualKind
    color_rgba: Optional[List[float]] = Field(
        None, min_length=4, max_length=4, description="0-1 floats"
    )
    ref: Optional[str] = None


class SpawnSpec(_StrictModel):
    position: List[float] = Field(..., min_length=3, max_length=3, description="meters")
    quaternion_xyzw: List[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0, 1.0], min_length=4, max_length=4
    )


class SensorMount(_StrictModel):
    parent_frame: str = Field(default="robot/base")
    position: List[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0], min_length=3, max_length=3
    )
    quaternion_xyzw: List[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0, 1.0], min_length=4, max_length=4
    )


class SensorSpec(_StrictModel):
    sensor_id: str = Field(..., min_length=1, max_length=64)
    sensor_type: SensorKind
    rate_hz: float = Field(..., gt=0.0, le=1000.0)
    frame_id: str = Field(..., min_length=1, max_length=128)
    mount: SensorMount = Field(default_factory=SensorMount)
    calibration: Optional[Dict[str, Any]] = Field(
        None, description="optional overrides (intrinsics, noise params)"
    )


class EntitySpec(_StrictModel):
    name: str = Field(..., min_length=1, max_length=128, description="stable within scenario")
    entity_type: NonRobotEntityRole
    spawn: SpawnSpec
    collision: CollisionSpec
    visual: VisualSpec = Field(default_factory=lambda: VisualSpec(kind="color"))
    dynamic: Optional[bool] = Field(None, description="default: entity_type != 'static'")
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


class EnvironmentSpec(_StrictModel):
    weather: str = Field(default="clear")
    time_of_day: str = Field(default="noon")


def epoch_ns_from_iso(value: str) -> int:
    """Parse an ISO-8601 time (``Z`` or offset required) to ns since epoch."""
    from datetime import datetime, timezone

    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("start_time_utc needs a timezone (e.g. 2026-01-01T00:00:00Z)")
    delta = dt.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


class ProvenanceSpec(_StrictModel):
    """Author-supplied provenance; runtime fields are added later by the sim."""

    label: Optional[str] = None
    submitted_by: Optional[str] = None
    schema_version: str = "provenance-v1"


class ScenarioManifest(_StrictModel):
    """Reproducible scenario manifest (roboreco-manifest-v1)."""

    schema_version: Literal["roboreco-manifest-v1"] = SCHEMA_VERSION
    scenario_id: str = Field(..., min_length=1, max_length=128)
    world_id: str = Field(..., min_length=1, max_length=128)
    seed: int = Field(..., ge=0)
    timestep_s: float = Field(..., gt=0.0, le=0.1, description="physics step seconds")
    duration_s: float = Field(..., gt=0.0, le=3600.0)
    geo_origin: GeoOrigin = Field(default_factory=lambda: GeoOrigin(lat=0.0, lon=0.0))
    entities: List[Annotated[Union[RobotSpec, EntitySpec], Field(discriminator="entity_type")]] = (
        Field(..., min_length=1)
    )
    environment: EnvironmentSpec = Field(default_factory=EnvironmentSpec)
    provenance: ProvenanceSpec = Field(default_factory=ProvenanceSpec)
    start_time_utc: Optional[str] = Field(
        None,
        description=(
            "ISO-8601 UTC wall-clock time of sim_time_s = 0. Anchors recording "
            "log times (ns since epoch). Omit to use the wall clock at recording "
            "start; set it for byte-identical recordings. Not part of the "
            "canonical hash: it moves the clock, not the scenario."
        ),
    )

    @field_validator("start_time_utc")
    @classmethod
    def _start_time_is_iso8601(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            epoch_ns_from_iso(v)
        return v

    def start_epoch_ns(self) -> Optional[int]:
        """``start_time_utc`` as ns since the Unix epoch (None when unset)."""
        return epoch_ns_from_iso(self.start_time_utc) if self.start_time_utc else None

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
        data = self.model_dump(mode="python")
        if data.get("start_time_utc") is None:
            data.pop("start_time_utc", None)  # unset: same dict as pre-clock manifests
        return data

    def canonical_hash(self) -> str:
        data = self.to_dict()
        data.pop("start_time_utc", None)  # clock anchor, not scenario content
        payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()
