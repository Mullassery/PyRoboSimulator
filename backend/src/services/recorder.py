"""roboreco-v1 MCAP recording profile (PHASE1 §6).

Channels:
  /roboreco/session            provenance-v1, once, first frame
  /roboreco/world/state        worldstate-v1 per step
  /roboreco/sensors/{name}     sensors-v1 per sensor tick
  /roboreco/gt/{robot}         worldstate subset (ground truth)
  /events                      pyroboreplay.Event-compatible records

Every message is JSON-encoded (jsonschema schema encoding). The envelope is
provenance-first: {"provenance": provenance-v1 dict, ..., "data": payload}.
Log/publish time are ns on the wire; payloads carry sim_time_s in seconds
(PHASE1 §2 clock rules).
"""

import base64
import io
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

from mcap.writer import Writer

from src.models.manifest import ScenarioManifest

_SAMPLE_JPEG = {
    "data": "",
    "width": 0,
    "height": 0,
    "encoding": "jpeg",
}


def _git_commit() -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=2
        )
        if out.returncode == 0:
            return out.stdout.strip() or None
    except Exception:
        pass
    return None


def provenance_v1(manifest: ScenarioManifest) -> Dict[str, Any]:
    """Build the provenance-v1 envelope (PHASE1 §5) for a sim session."""
    import mujoco

    return {
        "schema_version": "provenance-v1",
        "scenario_id": manifest.scenario_id,
        "scenario_version": str(getattr(manifest.provenance, "label", None) or "1"),
        "world_id": manifest.world_id,
        "seed": manifest.seed,
        "data_origin": "simulation",
        "producer": {"repo": "pyrobosimulator", "version": "0.12.6", "git_commit": _git_commit()},
        "sim_config": {
            "timestep_s": manifest.timestep_s,
            "physics": f"mujoco-{mujoco.__version__}",
            "profile_sha256": manifest.canonical_hash(),
        },
        "robot_id": None,
        "sensor_id": None,
        "model_version": None,
        "observation_ts_us": None,
        "confidence": None,
    }


class RoboRecoRecorder:
    """Write roboreco-v1 MCAP recordings driven by the ScenarioRunner."""

    def __init__(
        self,
        path,
        manifest: ScenarioManifest,
        calibrations: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self._path = Path(path)
        self._manifest = manifest
        self._provenance = provenance_v1(manifest)
        self._calibrations = calibrations or {}
        self._writer = Writer(open(self._path, "wb"))
        self._finished = False
        self._writer.start()
        self._channels: Dict[str, int] = {}

    def __enter__(self) -> "RoboRecoRecorder":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def flush(self) -> None:
        self._writer.flush()

    def close(self) -> None:
        if not self._finished:
            self._writer.finish()
            self._writer.flush()
            self._finished = True

    # ---------------- envelope plumbing ----------------

    def _envelope(self, payload: Dict[str, Any], ts_ns: int) -> Dict[str, Any]:
        env: Dict[str, Any] = {"provenance": dict(self._provenance)}
        env.update(payload)
        return env

    def _channel(self, topic: str, schema_name: str) -> int:
        if topic not in self._channels:
            schema = {
                "type": "object",
                "$id": f"https://mullassery.github.io/roboreco/schemas/{schema_name}",
            }
            sid = self._writer.register_schema(
                schema_name, "jsonschema", json.dumps(schema).encode()
            )
            self._channels[topic] = self._writer.register_channel(topic, "json", sid)
        return self._channels[topic]

    def _record(self, topic: str, schema_name: str, payload: Dict[str, Any], ts_ns: int) -> None:
        env = self._envelope(payload, ts_ns)
        cid = self._channel(topic, schema_name)
        self._writer.add_message(cid, ts_ns, json.dumps(env).encode(), ts_ns)

    # ---------------- channels (PHASE1 §6) ----------------

    def record_session(self) -> None:
        """provenance-v1 block, first frame — call exactly once."""
        self._record(
            "/roboreco/session",
            "provenance",
            dict(self._provenance),
            0,
        )

    def record_world_state(self, ws: Dict[str, Any], ts_ns: int) -> None:
        self._record(
            "/roboreco/world/state",
            "worldstate",
            {"sim_time_s": float(ws.get("sim_time_s", 0.0)), "data": ws},
            ts_ns,
        )

    def record_events(self, events, ts_ns: int) -> None:
        for event in events:
            self.record_event(event, ts_ns)

    def record_event(self, event: Dict[str, Any], ts_ns: int) -> None:
        eids = event.get("entity_ids") or []
        self._record(
            "/events",
            "events",
            {
                "sim_time_s": float(event.get("ts_sim_s", 0.0)),
                "event_type": event.get("kind"),
                "robot_id": eids[0] if eids else None,
                "sensor_type": None,
                "data": event,
            },
            ts_ns,
        )

    def record_sensor(self, name: str, sensor_data, ts_ns: int) -> None:
        st = getattr(sensor_data.sensor_type, "value", sensor_data.sensor_type)
        sensor_type = str(getattr(st, "value", st)).lower().replace("_camera", "")
        raw = sensor_data.raw_data if isinstance(sensor_data.raw_data, dict) else {}
        image_payload = self._jpeg_payload(name, raw.get("rgb"))
        data: Dict[str, Any] = {}
        if image_payload is not None:
            data["rgb"] = image_payload
        cal = self._calibration_for(name)
        payload = {
            "sim_time_s": float(sensor_data.timestamp),
            "sensor_id": sensor_data.sensor_name,
            "sensor_type": sensor_type,
            "robot_id": None,
            "frame_id": cal["frame_id"] if cal else name,
            "calibration": cal,
            "data": data,
        }
        self._record(f"/roboreco/sensors/{name}", "sensors", payload, ts_ns)

    def _calibration_for(self, name: str) -> Optional[Dict[str, Any]]:
        for sensor_id, block in self._calibrations.items():
            if name.endswith(sensor_id):
                return block
        return None

    def _jpeg_payload(self, name: str, rgb) -> Optional[Dict[str, Any]]:
        if rgb is None:
            return None
        from PIL import Image

        buf = io.BytesIO()
        Image.fromarray(rgb).save(buf, format="JPEG", quality=90)
        cal = self._calibration_for(name)
        return {
            "data": base64.b64encode(buf.getvalue()).decode("ascii"),
            "width": rgb.shape[1],
            "height": rgb.shape[0],
            "encoding": "jpeg",
            "frame_id": cal["frame_id"] if cal else name,
        }

    def record_gt(self, robot_name: str, gt_block: Dict[str, Any], ts_ns: int) -> None:
        self._record(
            f"/roboreco/gt/{robot_name}",
            "gt",
            {"sim_time_s": float(gt_block.get("sim_time_s", 0.0)), "data": gt_block},
            ts_ns,
        )
