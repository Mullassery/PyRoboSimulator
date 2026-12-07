"""Hand-off guarantees for roboreco-v1 recordings consumed by other repos.

Covers the integration defects found when real recordings were fed to
PyRoboFrames / pyroboreplay / PyRoboStudio:

- two robots carrying the same sensor name keep separate calibrations;
- ``ScenarioRunner.record_step`` writes GT every step and each sensor at its
  manifest rate (not every physics step);
- the session block is stamped at the first data frame, not at t=0.
"""

import copy
import json

import pytest

from src.models.manifest import ScenarioManifest

from .test_mujoco_calibration_gt import _manifest


@pytest.fixture
def mujoco_backend_cls():
    try:
        from src.simulators.mujoco_backend import MuJoCoBackend
    except ImportError as exc:
        pytest.skip(f"mujoco unavailable: {exc}")
    return MuJoCoBackend


def _two_robot_manifest() -> ScenarioManifest:
    d = _manifest().model_dump(mode="json")
    r2 = copy.deepcopy(d["entities"][0])
    r2["name"] = "robot_2"
    r2["spawn"]["position"] = [8.0, 5.0, 0.3]
    r2["sensors"][0]["frame_id"] = "robot_2/base/rgb_front"
    r2["sensors"][0]["mount"]["parent_frame"] = "robot_2/base"
    r2["sensors"][0]["calibration"] = {"width": 320, "height": 240, "fov": 90.0}
    d["entities"].insert(1, r2)
    return ScenarioManifest.model_validate(d)


def _read(path):
    from mcap.reader import make_reader

    out = []
    with open(path, "rb") as fh:
        for _s, ch, msg in make_reader(fh).iter_messages():
            out.append((ch.topic, msg.log_time, json.loads(msg.data)))
    return out


def test_same_sensor_name_on_two_robots_keeps_both_calibrations(mujoco_backend_cls):
    from src.services.scenario_runner import ScenarioRunner

    r = ScenarioRunner.from_manifest(_two_robot_manifest(), mujoco_backend_cls=mujoco_backend_cls)
    cals = r.calibrations()
    assert cals["robot_1/rgb_front"]["frame_id"] == "robot_1/base/rgb_front"
    assert cals["robot_2/rgb_front"]["frame_id"] == "robot_2/base/rgb_front"
    assert cals["robot_1/rgb_front"]["intrinsics"]["width"] == 640
    assert cals["robot_2/rgb_front"]["intrinsics"]["width"] == 320
    # ambiguous bare name must not silently resolve to one robot
    assert "rgb_front" not in cals


def test_record_step_channels_rates_and_session_stamp(mujoco_backend_cls, tmp_path):
    from src.services.recorder import RoboRecoRecorder
    from src.services.scenario_runner import ScenarioRunner

    r = ScenarioRunner.from_manifest(_two_robot_manifest(), mujoco_backend_cls=mujoco_backend_cls)
    path = tmp_path / "rec.mcap"
    steps = 40  # 0.08 s at 2 ms; 30 Hz camera -> 3 frames per robot
    with RoboRecoRecorder(path, manifest=r._manifest, calibrations=r.calibrations()) as rec:
        rec.record_session()
        for _ in range(steps):
            r.step()
            ws = r.build_world_state()
            r.record_step(rec, 1_000_000_000 + int(ws["sim_time_s"] * 1e9), world_state=ws)

    msgs = _read(path)
    topics = [t for t, _, _ in msgs]
    assert topics[0] == "/roboreco/session"
    first_data_ts = next(ts for t, ts, _ in msgs if t != "/roboreco/session")
    assert msgs[0][1] == first_data_ts  # no empty lead-in from t=0
    assert topics.count("/roboreco/world/state") == steps
    for name in ("robot_1", "robot_2", "target_box"):
        assert topics.count(f"/roboreco/gt/{name}") == steps
    if not any(t.startswith("/roboreco/sensors/") for t in topics):
        pytest.skip("MuJoCo rendering needs an OpenGL/EGL/OSMesa context")
    for robot in ("robot_1", "robot_2"):
        sensor = [p for t, _, p in msgs if t == f"/roboreco/sensors/{robot}/rgb_front"]
        assert 2 <= len(sensor) <= 4, len(sensor)
        assert {p["frame_id"] for p in sensor} == {f"{robot}/base/rgb_front"}
        assert {p["robot_id"] for p in sensor} == {r.entity_ids[robot]}


def _record(manifest, path, steps=5):
    from src.services.recorder import RoboRecoRecorder
    from src.services.scenario_runner import ScenarioRunner

    r = ScenarioRunner.from_manifest(manifest)
    with RoboRecoRecorder(path, manifest=manifest, calibrations=r.calibrations()) as rec:
        rec.record_session()
        for _ in range(steps):
            r.step()
            r.record_step(rec, world_state=r.build_world_state())
    return rec


def _with_start(start):
    d = _manifest().model_dump(mode="json")
    d["start_time_utc"] = start
    return ScenarioManifest.model_validate(d)


def test_log_times_are_epoch_ns_from_manifest_anchor(mujoco_backend_cls, tmp_path):
    m = _with_start("2026-01-01T00:00:00Z")
    _record(m, tmp_path / "a.mcap")
    msgs = _read(tmp_path / "a.mcap")
    anchor = 1_767_225_600 * 1_000_000_000
    session = msgs[0][2]
    assert session["clock"]["epoch_anchor_ns"] == anchor
    assert session["clock"]["source"] == "manifest.start_time_utc"
    for topic, log_time, env in msgs[1:]:
        if topic == "/events":  # event payload time is the event's, logged at its step
            assert log_time >= anchor + int(round(env["sim_time_s"] * 1e9))
            continue
        assert log_time == anchor + int(round(env["sim_time_s"] * 1e9)), topic


def test_wall_clock_anchor_when_unset(mujoco_backend_cls, tmp_path):
    import time

    before = time.time_ns()
    _record(_manifest(), tmp_path / "w.mcap", steps=2)
    session = _read(tmp_path / "w.mcap")[0][2]
    assert session["clock"]["source"] == "wall_clock_at_record_start"
    assert before <= session["clock"]["epoch_anchor_ns"] <= time.time_ns()


def test_fixed_anchor_gives_byte_identical_recordings(mujoco_backend_cls, tmp_path):
    m = _with_start("2026-01-01T00:00:00Z")
    _record(m, tmp_path / "1.mcap")
    _record(m, tmp_path / "2.mcap")

    def strip(p):
        return [(t, ts, {k: v for k, v in e.items() if k != "provenance"}) for t, ts, e in _read(p)]

    assert strip(tmp_path / "1.mcap") == strip(tmp_path / "2.mcap")


def test_start_time_does_not_change_manifest_hash():
    assert (
        _with_start("2026-01-01T00:00:00Z").canonical_hash() == _with_start(None).canonical_hash()
    )
    assert (
        _with_start("2026-06-01T00:00:00Z").canonical_hash() == _with_start(None).canonical_hash()
    )


def test_start_time_needs_timezone():
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        _with_start("2026-01-01T00:00:00")


def test_producer_version_matches_package_version():
    """provenance-v1 producer.version must track the released package version."""
    import re
    from pathlib import Path

    from src.services.recorder import PRODUCER_VERSION

    root = Path(__file__).resolve().parents[2]
    pyproject = (root / "pyproject.toml").read_text()
    assert PRODUCER_VERSION == re.search(r'^version = "([^"]+)"', pyproject, re.M).group(1)
