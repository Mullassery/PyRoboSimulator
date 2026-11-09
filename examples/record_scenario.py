"""Record a manifest-driven scenario to a roboreco-v1 MCAP file.

Runs the Phase-2 pipeline end to end: roboreco-manifest-v1 scenario ->
ScenarioRunner -> RoboRecoRecorder -> MCAP file, then round-trips it with
the MCAP reader (channels + messages) to prove the recording is consumable.

Usage: python examples/record_scenario.py [output.mcap]
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from mcap.reader import make_reader  # noqa: E402

from src.models.manifest import SCHEMA_VERSION, ScenarioManifest  # noqa: E402
from src.services.recorder import RoboRecoRecorder  # noqa: E402
from src.services.scenario_runner import ScenarioRunner  # noqa: E402

MANIFEST = {
    "schema_version": SCHEMA_VERSION,
    "scenario_id": "example-recording",
    "world_id": "flat-floor",
    "seed": 7,
    "timestep_s": 0.002,
    "duration_s": 2.0,
    "geo_origin": {"lat": 52.0, "lon": 13.0, "alt": 100.0},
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
                        "quaternion_xyzw": [0.0, math.sqrt(0.5), 0.0, math.sqrt(0.5)],
                    },
                    "calibration": {"width": 160, "height": 120, "fov": 60.0},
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


def main() -> None:
    out_path = sys.argv[1] if len(sys.argv) > 1 else "record_scenario_out.mcap"
    manifest = ScenarioManifest.model_validate(MANIFEST)
    runner = ScenarioRunner.from_manifest(manifest)
    backend = runner._backend
    if hasattr(backend, "enable_rendering"):
        backend.enable_rendering()

    with RoboRecoRecorder(
        out_path, manifest=manifest, calibrations=runner.calibrations()
    ) as rec:
        rec.record_session()
        for _ in range(20):
            runner.step()
            ws = runner.build_world_state()
            ts = 1_000_000_000 + int(ws["sim_time_s"] * 1e9)
            rec.record_world_state(ws, ts)
            rec.record_events(ws["events"], ts)
            gt = runner.ground_truth()
            for name, eid in runner.entity_ids.items():
                if gt.get(eid):
                    rec.record_gt(name, gt[eid], ts)
            sensor = backend.get_sensor_data("robot_1", "rgb_front")
            rec.record_sensor("robot_1/rgb_front", sensor, ts)

    # round-trip: read the recording back
    counts: dict = {}
    with open(out_path, "rb") as f:
        for _, channel, msg in make_reader(f).iter_messages():
            counts[channel.topic] = counts.get(channel.topic, 0) + 1
            _ = msg.log_time

    print(f"recorded -> {out_path} ({os.path.getsize(out_path)} bytes)")
    for topic in sorted(counts):
        print(f"  {topic}: {counts[topic]} messages")


if __name__ == "__main__":
    main()
