"""Write real roboreco-v1 recordings that downstream repos use as test fixtures.

Consumers (PyRoboFrames, pyroboreplay, PyRoboStudio) must be tested against
what this simulator actually writes, not hand-authored look-alikes. This
script produces small recordings covering the shapes that broke hand-offs:

- ``handoff_two_robots.mcap``: two robots both carrying ``rgb_front`` (a
  30 Hz camera on a 500 Hz physics loop, so camera frames arrive on a
  fraction of steps), an obstacle listed *before* the robots so channel
  order cannot be mistaken for "primary robot", and a target visible in
  both cameras.
- ``handoff_state_only.mcap``: world state + events only (no ground truth,
  no sensors), the minimal recording a headless run can produce.

Usage (from the backend venv)::

    python examples/make_handoff_fixtures.py OUT_DIR

then copy the files into each consumer's fixture directory (see
``PyRoboStudio/scripts/ecosystem/handoff_check.py --refresh-fixtures``).
"""

import copy
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from src.models.manifest import SCHEMA_VERSION, ScenarioManifest  # noqa: E402
from src.services.recorder import RoboRecoRecorder  # noqa: E402
from src.services.scenario_runner import ScenarioRunner  # noqa: E402

STEPS = 60  # 0.12 s at 2 ms -> 4 camera frames per robot at 30 Hz


def _camera(robot: str, width: int) -> dict:
    return {
        "sensor_id": "rgb_front",
        "sensor_type": "rgb",
        "rate_hz": 30.0,
        "frame_id": f"{robot}/base/rgb_front",
        "mount": {
            "parent_frame": f"{robot}/base",
            "position": [0.0, 0.0, 0.0],
            # Ry(+90deg): looks along world -x
            "quaternion_xyzw": [0.0, math.sqrt(0.5), 0.0, math.sqrt(0.5)],
        },
        "calibration": {"width": width, "height": width * 3 // 4, "fov": 60.0},
    }


MANIFEST = {
    "schema_version": SCHEMA_VERSION,
    "scenario_id": "handoff-fixture",
    "world_id": "flat-floor",
    "seed": 11,
    "timestep_s": 0.002,
    "duration_s": 1.0,
    "geo_origin": {"lat": 52.0, "lon": 13.0, "altitude": 100.0},
    # fixed clock anchor -> byte-identical fixtures on every regeneration
    "start_time_utc": "2026-01-01T00:00:00Z",
    "entities": [
        {   # obstacle first on purpose: write order != robot order
            "name": "target_box",
            "entity_type": "static",
            "spawn": {"position": [7.0, 5.0, 0.3]},
            "collision": {"kind": "box", "box": [0.4, 0.4, 0.4]},
            "visual": {"kind": "color", "color_rgba": [1.0, 0.0, 0.0, 1.0]},
        },
        {
            "name": "robot_1",
            "entity_type": "robot",
            "spawn": {"position": [10.0, 5.0, 0.3]},
            "collision": {"kind": "sphere", "radius": 0.2},
            "visual": {"kind": "color", "color_rgba": [0.2, 0.4, 0.8, 1.0]},
            "sensors": [_camera("robot_1", 160)],
        },
        {
            "name": "robot_2",
            "entity_type": "robot",
            "spawn": {"position": [9.0, 5.6, 0.3]},
            "collision": {"kind": "sphere", "radius": 0.2},
            "visual": {"kind": "color", "color_rgba": [0.2, 0.8, 0.4, 1.0]},
            "sensors": [_camera("robot_2", 128)],
        },
    ],
}


def write_two_robots(path: str) -> None:
    manifest = ScenarioManifest.model_validate(MANIFEST)
    runner = ScenarioRunner.from_manifest(manifest)
    with RoboRecoRecorder(path, manifest=manifest, calibrations=runner.calibrations()) as rec:
        rec.record_session()
        for _ in range(STEPS):
            runner.step()
            runner.record_step(rec, world_state=runner.build_world_state())


def write_state_only(path: str) -> None:
    d = copy.deepcopy(MANIFEST)
    d["scenario_id"] = "handoff-state-only"
    for e in d["entities"]:
        e.pop("sensors", None)
    manifest = ScenarioManifest.model_validate(d)
    runner = ScenarioRunner.from_manifest(manifest)
    with RoboRecoRecorder(path, manifest=manifest) as rec:
        rec.record_session()
        for _ in range(20):
            runner.step()
            ws = runner.build_world_state()
            rec.record_world_state(ws)
            rec.record_events(ws["events"])


def main() -> None:
    out = sys.argv[1] if len(sys.argv) > 1 else "."
    os.makedirs(out, exist_ok=True)
    for name, fn in (("handoff_two_robots.mcap", write_two_robots),
                     ("handoff_state_only.mcap", write_state_only)):
        path = os.path.join(out, name)
        fn(path)
        print(f"{path} ({os.path.getsize(path)} bytes)")


if __name__ == "__main__":
    main()
