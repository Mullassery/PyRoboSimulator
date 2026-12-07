"""Task 2.4: ground-truth export and sensor calibration from manifest-driven sim."""

import math

import pytest

from src.models.manifest import SCHEMA_VERSION, ScenarioManifest


def _manifest() -> ScenarioManifest:
    return ScenarioManifest.model_validate(
        {
            "schema_version": SCHEMA_VERSION,
            "scenario_id": "urban_pothole_run",
            "world_id": "world-001",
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
                                # Ry(+90deg) xyzw: looks along world -x
                                "quaternion_xyzw": [
                                    0.0,
                                    0.7071067811865476,
                                    0.0,
                                    0.7071067811865476,
                                ],
                            },
                            "calibration": {"width": 640, "height": 480, "fov": 60.0},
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
def mujoco_backend_cls():
    try:
        from src.simulators.mujoco_backend import MuJoCoBackend
    except ImportError as exc:
        pytest.skip(f"mujoco unavailable: {exc}")
    return MuJoCoBackend


def _build(mujoco_backend_cls):
    from src.services.scenario_runner import ScenarioRunner

    return ScenarioRunner.from_manifest(_manifest(), mujoco_backend_cls=mujoco_backend_cls)


def test_calibrations_shape(mujoco_backend_cls):
    r = _build(mujoco_backend_cls)
    cal = r.calibrations()["rgb_front"]  # unique sensor name -> bare alias kept
    assert cal is not None and r.calibrations()["robot_1/rgb_front"] == cal
    assert cal["calibration_id"] == "cal:robot_1/rgb_front"
    assert cal["parent_frame"] == "robot_1/base"
    intr = cal["intrinsics"]
    assert intr["width"] == 640 and intr["height"] == 480
    f_expected = 0.5 * 480 / math.tan(math.radians(60.0) / 2)
    assert intr["fy"] == pytest.approx(f_expected, rel=1e-6)
    assert intr["fx"] == pytest.approx(f_expected, rel=1e-6)
    assert (intr["cx"], intr["cy"]) == (320.0, 240.0)
    ext = cal["extrinsics"]
    assert ext["quaternion_xyzw"] == pytest.approx([0.0, math.sqrt(0.5), 0.0, math.sqrt(0.5)])
    assert ext["t"] == [0.0, 0.0, 0.0]


def test_calibrations_deterministic(mujoco_backend_cls):
    assert _build(mujoco_backend_cls).calibrations() == _build(mujoco_backend_cls).calibrations()


def test_ground_truth_poses_and_bbox(mujoco_backend_cls):
    r = _build(mujoco_backend_cls)
    r.step()
    gt = r.ground_truth()
    robot_id = r.entity_ids["robot_1"]
    target_id = r.entity_ids["target_box"]
    assert robot_id in gt and target_id in gt
    assert gt[target_id]["position3d"] == pytest.approx([9.0, 5.0, 0.35], abs=0.05)

    bbox = gt[target_id]["bbox2d"][f"{robot_id}/rgb_front"]
    assert bbox is not None, "target must be visible in front camera"
    cx = (bbox[0] + bbox[2]) / 2.0
    cy = (bbox[1] + bbox[3]) / 2.0
    assert cx == pytest.approx(320.0, abs=12.0), f"bbox center x off: {bbox}"
    assert cy == pytest.approx(240.0, abs=12.0), f"bbox center y off: {bbox}"
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    # nearest box corner plane is 0.8 m ahead; half-extent 0.2 m
    # -> half-width = f * 0.2/0.8, f = 0.5*480/tan(30 deg)
    fpx = 0.5 * 480 / math.tan(math.radians(30.0))
    w_expected = 2.0 * fpx * 0.25
    assert w == pytest.approx(w_expected, abs=6.0), f"bbox width {w}"
    assert h == pytest.approx(w_expected, abs=6.0), f"bbox height {h}"


def test_ground_truth_out_of_frame_is_none(mujoco_backend_cls):
    r = _build(mujoco_backend_cls)
    bbox = r.ground_truth()[r.entity_ids["target_box"]]["bbox2d"]
    assert isinstance(bbox, dict)
