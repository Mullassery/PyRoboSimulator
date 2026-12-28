"""roboreco-v1 MCAP recording profile (PHASE1 §6): channel set, envelope shape,
monotonic log time, provenance-first records, session block first."""

import json
import math

import pytest
from mcap.reader import make_reader

from src.models.manifest import SCHEMA_VERSION, ScenarioManifest
from src.services.recorder import RoboRecoRecorder
from src.services.scenario_runner import ScenarioRunner
from src.simulators.mujoco_backend import MuJoCoBackend


def _manifest(cam_w=64, cam_h=48):
    return ScenarioManifest.model_validate(
        {
            "schema_version": SCHEMA_VERSION,
            "scenario_id": "mcap-session",
            "world_id": "flat-floor",
            "seed": 7,
            "timestep_s": 0.002,
            "duration_s": 2.0,
            "entities": [
                {
                    "name": "robot_1",
                    "entity_type": "robot",
                    "spawn": {"position": [10.0, 5.0, 0.3]},
                    "collision": {"kind": "sphere", "radius": 0.2},
                    "visual": {"kind": "color", "color_rgba": [0.2, 0.4, 0.8, 1.0]},
                    "sensors": [
                        {
                            "sensor_id": "rgb_front",
                            "sensor_type": "rgb",
                            "rate_hz": 30.0,
                            "frame_id": "robot_1/base/rgb_front",
                            "mount": {
                                "parent_frame": "robot_1/base",
                                "position": [0.0, 0.0, 0.0],
                                "quaternion_xyzw": [
                                    0.0,
                                    math.sqrt(0.5),
                                    0.0,
                                    math.sqrt(0.5),
                                ],
                            },
                            "calibration": {
                                "width": cam_w,
                                "height": cam_h,
                                "fov": 60.0,
                            },
                        }
                    ],
                },
                {
                    "name": "target_box",
                    "entity_type": "static",
                    "spawn": {"position": [9.0, 5.0, 0.3]},
                    "collision": {"kind": "box", "box": [0.4, 0.4, 0.4]},
                    "visual": {"kind": "color", "color_rgba": [1.0, 0.0, 0.0, 1.0]},
                },
            ],
        }
    )


@pytest.fixture
def backend_cls():
    return MuJoCoBackend


def _runner(manifest, backend_cls):
    from src.simulators.backend_interface import (
        PhysicsEngineType,
        RenderingBackend,
        SimulatorConfig,
        SimulatorType,
    )

    backend = backend_cls(seed=manifest.seed)
    runner = ScenarioRunner(manifest, backend)
    backend.initialize(
        SimulatorConfig(
            simulator_type=SimulatorType.MUJOCO,
            physics_engine=PhysicsEngineType.MUJOCO_PHYSICS,
            rendering_backend=RenderingBackend.HEADLESS,
            headless_mode=True,
            timestep_ms=manifest.timestep_s * 1000.0,
            seed=manifest.seed,
        )
    )
    for entity in manifest.entities:
        runner._spawn_entity(entity)
    return runner


def _records(path):
    with open(path, "rb") as f:
        out = []
        for schema, channel, message in make_reader(f).iter_messages():
            out.append(
                {
                    "topic": channel.topic,
                    "log_time": message.log_time,
                    "data": json.loads(message.data),
                }
            )
        return out


def _ts_ws(ws):
    return 1_000_000_000 + int(ws["sim_time_s"] * 1e9)


def test_roboreco_profile_channel_set_and_shapes(tmp_path, backend_cls):
    manifest = _manifest()
    r = _runner(manifest, backend_cls)
    r._backend.enable_rendering()
    rec_path = tmp_path / "session.mcap"

    with RoboRecoRecorder(rec_path, manifest=manifest, calibrations=r.calibrations()) as rec:
        rec.record_session()
        for _ in range(3):
            r.step()
            ws = r.build_world_state()
            ts = _ts_ws(ws)
            rec.record_world_state(ws, ts)
            rec.record_events(ws["events"], ts)
            for name in r.entity_ids:
                gt_block = r.ground_truth().get(r.entity_ids[name])
                if gt_block is not None:
                    rec.record_gt(name, gt_block, ts)
            sensor = r._backend.get_sensor_data("robot_1", "rgb_front")
            rec.record_sensor("robot_1/rgb_front", sensor, ts)

    records = _records(rec_path)
    topics = {rec["topic"] for rec in records}
    assert topics == {
        "/roboreco/session",
        "/roboreco/world/state",
        "/roboreco/gt/robot_1",
        "/roboreco/gt/target_box",
        "/roboreco/sensors/robot_1/rgb_front",
        "/events",
    }

    # session once, first frame
    sessions = [rec for rec in records if rec["topic"] == "/roboreco/session"]
    assert len(sessions) == 1
    assert records[0]["topic"] == "/roboreco/session"

    # sorted time across the whole recording
    times = [rec["log_time"] for rec in records]
    assert times == sorted(times)

    # three world states, seq 0..2
    ws_records = [rec for rec in records if rec["topic"] == "/roboreco/world/state"]
    assert [rec["data"]["data"]["seq"] for rec in ws_records] == [0, 1, 2]
    assert all(rec["data"]["data"]["schema_version"] == "worldstate-v1" for rec in ws_records)

    # worldstate entities keyed by deterministic entity ids
    for rec in ws_records:
        found = {e["entity_id"] for e in rec["data"]["data"]["entities"]}
        assert set(r.entity_ids.values()) <= found

    # every envelope is provenance-first
    for rec in records:
        assert next(iter(rec["data"].keys())) == "provenance", rec["topic"]


def test_session_provenance_v1(tmp_path, backend_cls):
    manifest = _manifest()
    r = _runner(manifest, backend_cls)
    rec_path = tmp_path / "session.mcap"

    with RoboRecoRecorder(rec_path, manifest=manifest, calibrations=r.calibrations()) as rec:
        rec.record_session()

    (session,) = [rec["data"] for rec in _records(rec_path) if rec["topic"] == "/roboreco/session"]
    assert session["schema_version"] == "provenance-v1"
    assert session["scenario_id"] == "mcap-session"
    assert session["world_id"] == "flat-floor"
    assert session["seed"] == 7
    assert session["data_origin"] == "simulation"
    assert session["producer"]["repo"] == "pyrobosimulator"
    assert session["sim_config"]["timestep_s"] == pytest.approx(0.002)
    assert session["sim_config"]["profile_sha256"] == manifest.canonical_hash()
    assert session["sim_config"]["physics"].startswith("mujoco")


def test_event_records_are_replay_event_compatible(tmp_path, backend_cls):
    manifest = _manifest()
    r = _runner(manifest, backend_cls)
    rec_path = tmp_path / "session.mcap"

    with RoboRecoRecorder(rec_path, manifest=manifest, calibrations=r.calibrations()) as rec:
        rec.record_session()
        for _ in range(3):
            r.step()
            ws = r.build_world_state()
            rec.record_events(ws["events"], _ts_ws(ws))

    events = [rec["data"] for rec in _records(rec_path) if rec["topic"] == "/events"]
    kinds = [e["event_type"] for e in events]
    assert kinds.count("entity_added") == 2
    for e in events:
        assert e["sensor_type"] is None
        assert e["robot_id"] in set(r.entity_ids.values()) or e["robot_id"] is None
        assert next(iter(e.keys())) == "provenance"
        # sim time rides on every event record for replay alignment
        assert "sim_time_s" in e


def test_sensor_records_round_trip(tmp_path, backend_cls):
    manifest = _manifest()
    r = _runner(manifest, backend_cls)
    r._backend.enable_rendering()
    rec_path = tmp_path / "session.mcap"

    with RoboRecoRecorder(rec_path, manifest=manifest, calibrations=r.calibrations()) as rec:
        rec.record_session()
        r.step()
        ws = r.build_world_state()
        ts = _ts_ws(ws)
        sensor = r._backend.get_sensor_data("robot_1", "rgb_front")
        rec.record_sensor("robot_1/rgb_front", sensor, ts)

    (sensor_rec,) = [
        rec for rec in _records(rec_path) if rec["topic"] == "/roboreco/sensors/robot_1/rgb_front"
    ]
    payload = sensor_rec["data"]
    assert payload["sensor_id"] == "robot_1_rgb_front"
    assert payload["sensor_type"] == "rgb"
    assert payload["frame_id"] == "robot_1/base/rgb_front"
    img = payload["data"]["rgb"]
    assert img["width"] == 64 and img["height"] == 48
    assert img["encoding"] == "jpeg"
    # real render: non-trivial payload
    assert len(img["data"]) > 100


def test_gt_records_carry_ground_truth(tmp_path, backend_cls):
    manifest = _manifest()
    r = _runner(manifest, backend_cls)
    rec_path = tmp_path / "session.mcap"

    with RoboRecoRecorder(rec_path, manifest=manifest, calibrations=r.calibrations()) as rec:
        rec.record_session()
        r.step()
        ws = r.build_world_state()
        ts = _ts_ws(ws)
        gt = r.ground_truth()
        for name in r.entity_ids:
            rec.record_gt(name, gt[r.entity_ids[name]], ts)

    gt_recs = [
        rec["data"] for rec in _records(rec_path) if rec["topic"].startswith("/roboreco/gt/")
    ]
    assert len(gt_recs) == 2
    for gr in gt_recs:
        assert "position3d" in gr["data"]
        assert "quaternion_xyzw" in gr["data"]
        assert gr["data"]["bbox2d"] is not None


def test_every_sensor_type_round_trips(tmp_path, backend_cls):
    """What is recorded decodes to what the sensor reads."""
    import base64

    import numpy as np

    data = _manifest().to_dict()
    robot = next(e for e in data["entities"] if e["entity_type"] == "robot")
    robot["sensors"] = [
        {
            "sensor_id": kind,
            "sensor_type": kind,
            "rate_hz": 100.0,
            "frame_id": f"robot_1/base/{kind}",
            "calibration": {"width": 32, "height": 24, "fov": 70.0},
        }
        for kind in ("depth", "lidar", "thermal", "imu", "gps")
    ]
    manifest = ScenarioManifest.model_validate(data)
    r = _runner(manifest, backend_cls)
    r._backend.enable_rendering()
    r.step(5)
    # A twin gives the same noise draws without disturbing the recorded run.
    twin = _runner(manifest, backend_cls)
    twin._backend.enable_rendering()
    twin.step(5)
    live = {k: twin._backend.get_sensor_data("robot_1", k).raw_data
            for k in ("depth", "lidar", "thermal", "imu", "gps")}  # fmt: skip

    path = tmp_path / "all.mcap"
    with RoboRecoRecorder(path, manifest=manifest, calibrations=r.calibrations()) as rec:
        rec.record_session()
        r.record_step(rec)
    got = {
        m["topic"].rsplit("/", 1)[-1]: m["data"]["data"]
        for m in _records(path)
        if m["topic"].startswith("/roboreco/sensors/")
    }
    assert set(got) == set(live)

    def pixels(block):
        raw = np.frombuffer(base64.b64decode(block["data"]), dtype="<f4")
        return raw.reshape(block["height"], block["width"])

    assert "rgb" not in got["depth"]
    np.testing.assert_array_equal(pixels(got["depth"]["depth"]), live["depth"]["depth"])
    np.testing.assert_array_equal(pixels(got["thermal"]["thermal"]), live["thermal"]["image"])
    ranges = [np.inf if d is None else d for d in got["lidar"]["ranges"]]
    np.testing.assert_allclose(ranges, live["lidar"]["ranges"])
    assert len(got["lidar"]["points"]) == int(np.isfinite(live["lidar"]["ranges"]).sum())
    assert got["imu"]["accel"] == pytest.approx(live["imu"]["accel"])
    assert got["imu"]["gyro"] == pytest.approx(live["imu"]["gyro"])
    assert got["gps"]["lat"] == live["gps"]["lat"] and got["gps"]["lon"] == live["gps"]["lon"]
