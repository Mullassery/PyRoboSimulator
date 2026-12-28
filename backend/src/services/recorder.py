"""roboreco-v1 MCAP recording profile (PHASE1 §6).

Channels:
  /roboreco/session            provenance-v1, once, first frame
  /roboreco/world/state        worldstate-v1 per step
  /roboreco/sensors/{name}     sensors-v1 per sensor tick
  /roboreco/gt/{robot}         worldstate subset (ground truth)
  /events                      pyroboreplay.Event-compatible records

Every message is JSON-encoded (jsonschema schema encoding). The envelope is
provenance-first: {"provenance": provenance-v1 dict, ..., "data": payload}.

Clock (PHASE1 §2): payloads carry sim_time_s (authoritative, seconds); MCAP
log/publish times are ns since the Unix epoch:

    log_time_ns = epoch_anchor_ns + round(sim_time_s * 1e9)

``epoch_anchor_ns`` is the manifest's ``start_time_utc`` when set (byte-identical
recordings), else the wall clock when the recorder opens. The session message
carries ``clock = {"epoch_anchor_ns", "source", "log_time"}`` so consumers can map
either way. Wall time never enters physics.
"""

import base64
import io
import json
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np
from mcap.writer import Writer

from src.models.manifest import ScenarioManifest

# Package version stamped into provenance-v1 ``producer.version``; kept equal
# to the root pyproject version by tests/test_recording_handoff.py.
PRODUCER_VERSION = "0.14.1"

_SAMPLE_JPEG = {
    "data": "",
    "width": 0,
    "height": 0,
    "encoding": "jpeg",
}


def _float_image(image: Any, unit: str) -> Dict[str, Any]:
    """Row-major little-endian float32 pixels, base64-encoded."""
    pixels = np.asarray(image, dtype="<f4")
    return {
        "data": base64.b64encode(pixels.tobytes()).decode("ascii"),
        "width": pixels.shape[1],
        "height": pixels.shape[0],
        "encoding": "32FC1",
        "unit": unit,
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
        "producer": {
            "repo": "pyrobosimulator",
            "version": PRODUCER_VERSION,
            "git_commit": _git_commit(),
        },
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
        path: Any,
        manifest: ScenarioManifest,
        calibrations: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self._path = Path(path)
        self._manifest = manifest
        self._provenance = provenance_v1(manifest)
        self._calibrations = calibrations or {}
        anchor = manifest.start_epoch_ns() if hasattr(manifest, "start_epoch_ns") else None
        self.clock = {
            "epoch_anchor_ns": int(anchor) if anchor is not None else time.time_ns(),
            "source": (
                "manifest.start_time_utc" if anchor is not None else "wall_clock_at_record_start"
            ),
            "log_time": "epoch_anchor_ns + sim_time_s * 1e9",
        }
        self._writer = Writer(open(self._path, "wb"))
        self._finished = False
        self._writer.start()
        self._channels: Dict[str, int] = {}
        self._session_pending = False

    def log_time_ns(self, sim_time_s: float) -> int:
        """MCAP log time (ns since epoch) for a sim time (PHASE1 §2)."""
        return self.clock["epoch_anchor_ns"] + int(round(float(sim_time_s) * 1e9))

    def __enter__(self) -> "RoboRecoRecorder":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def flush(self) -> None:
        self._writer.flush()

    def close(self) -> None:
        if not self._finished:
            if self._session_pending:
                self._write_session(self.log_time_ns(0.0))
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

    def _record(
        self, topic: str, schema_name: str, payload: Dict[str, Any], ts_ns: Optional[int]
    ) -> None:
        if ts_ns is None:
            ts_ns = self.log_time_ns(payload.get("sim_time_s", 0.0))
        if self._session_pending and topic != "/roboreco/session":
            # session block lands at the first data frame's time, so the
            # recording's timeline does not start with an empty lead-in
            self._write_session(ts_ns)
        env = self._envelope(payload, ts_ns)
        cid = self._channel(topic, schema_name)
        self._writer.add_message(cid, ts_ns, json.dumps(env).encode(), ts_ns)

    # ---------------- channels (PHASE1 §6) ----------------

    def record_session(self, ts_ns: Optional[int] = None) -> None:
        """provenance-v1 block, first frame — call exactly once.

        Without ``ts_ns`` the block is written just before the first data
        message, stamped with that message's log time.
        """
        if ts_ns is None:
            self._session_pending = True
            return
        self._write_session(ts_ns)

    def _write_session(self, ts_ns: int) -> None:
        self._session_pending = False
        payload = dict(self._provenance)
        payload["clock"] = dict(self.clock)
        self._record("/roboreco/session", "provenance", payload, ts_ns)

    def record_world_state(self, ws: Dict[str, Any], ts_ns: Optional[int] = None) -> None:
        self._record(
            "/roboreco/world/state",
            "worldstate",
            {"sim_time_s": float(ws.get("sim_time_s", 0.0)), "data": ws},
            ts_ns,
        )

    def record_events(self, events: Any, ts_ns: Optional[int] = None) -> None:
        for event in events:
            self.record_event(event, ts_ns)

    def record_event(self, event: Dict[str, Any], ts_ns: Optional[int] = None) -> None:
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

    def record_sensor(
        self,
        name: str,
        sensor_data: Any,
        ts_ns: Optional[int] = None,
        robot_id: Optional[str] = None,
    ) -> None:
        st = getattr(sensor_data.sensor_type, "value", sensor_data.sensor_type)
        sensor_type = str(getattr(st, "value", st)).lower().replace("_camera", "")
        raw = sensor_data.raw_data if isinstance(sensor_data.raw_data, dict) else {}
        data = self._sensor_payload(name, sensor_type, raw)
        cal = self._calibration_for(name)
        payload = {
            "sim_time_s": float(sensor_data.timestamp),
            "sensor_id": sensor_data.sensor_name,
            "sensor_type": sensor_type,
            "robot_id": robot_id,
            "frame_id": cal["frame_id"] if cal else name,
            "calibration": cal,
            "data": data,
        }
        pose = (getattr(sensor_data, "metadata", None) or {}).get("pose_world")
        if pose is not None:  # the mount alone does not say where a moving link is
            payload["pose_world"] = pose
        self._record(f"/roboreco/sensors/{name}", "sensors", payload, ts_ns)

    def _sensor_payload(self, name: str, sensor_type: str, raw: Dict[str, Any]) -> Dict[str, Any]:
        """Each sensor's reading, JSON-ready (sensors-v1 ``data``)."""
        if sensor_type == "depth":  # infinite where nothing was seen
            return {"depth": _float_image(raw["depth"], "m")}
        if sensor_type == "thermal":
            return {
                "thermal": _float_image(raw["image"], "degC"),
                "ambient_temp_c": raw["ambient_temp_c"],
            }
        if sensor_type == "lidar":
            hit = np.isfinite(raw["ranges"])
            return {
                "frame": "world",
                "points": raw["points"][hit].tolist(),  # beams that hit something
                "intensities": raw["intensities"][hit].tolist(),
                # JSON has no infinity: null where a beam hit nothing
                "ranges": [float(d) if ok else None for d, ok in zip(raw["ranges"], hit)],
            }
        if sensor_type == "imu":
            return {
                "accel": list(raw["accel"]),
                "gyro": list(raw["gyro"]),
                "quaternion_xyzw": list(raw["quat"]),
            }
        if sensor_type == "gps":
            return {key: raw[key] for key in ("lat", "lon", "alt", "cep_m")}
        image = self._jpeg_payload(name, raw.get("rgb"))
        if image is None:
            raise ValueError(f"sensor {name} ({sensor_type}): no recordable data")
        return {"rgb": image}

    def _calibration_for(self, name: str) -> Optional[Dict[str, Any]]:
        """Exact ``<robot>/<sensor_id>`` match first; suffix match only if unique."""
        if name in self._calibrations:
            return self._calibrations[name]
        hits = {
            id(block): block
            for key, block in self._calibrations.items()
            if name.endswith("/" + key) or name.endswith("_" + key) or key.endswith("/" + name)
        }
        return next(iter(hits.values())) if len(hits) == 1 else None

    def _jpeg_payload(self, name: str, rgb: Any) -> Optional[Dict[str, Any]]:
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

    def record_gt(
        self, robot_name: str, gt_block: Dict[str, Any], ts_ns: Optional[int] = None
    ) -> None:
        self._record(
            f"/roboreco/gt/{robot_name}",
            "gt",
            {"sim_time_s": float(gt_block.get("sim_time_s", 0.0)), "data": gt_block},
            ts_ns,
        )
