"""Regression tests for the simulation defects found in the December 2026 audit.

Each test compares the backend with theory, with geometry, or with rendered
pixels, not with the backend's own earlier output.
"""

import math

import numpy as np
import pytest

mujoco = pytest.importorskip("mujoco")

from src.simulators.backend_interface import (  # noqa: E402
    CameraConfig,
    IMUConfig,
    LidarConfig,
    PhysicsEngineType,
    RenderingBackend,
    RobotConfig,
    RobotType,
    SensorConfig,
    SensorType,
    SimulatorConfig,
    SimulatorType,
)
from src.simulators.mujoco_backend import MuJoCoBackend  # noqa: E402

ARM = "tests/fixtures/mujoco/simple_arm.urdf"
IDENTITY = (0.0, 0.0, 0.0, 1.0)
EARTH = (0.0, 0.0, -9.81)
WEIGHTLESS = (0.0, 0.0, 0.0)


@pytest.fixture(autouse=True)
def _in_backend_dir(request, monkeypatch):
    monkeypatch.chdir(request.config.rootpath)


def make(gravity=EARTH, seed=1, timestep_ms=1.0):
    backend = MuJoCoBackend(seed=seed)
    backend.initialize(
        SimulatorConfig(
            simulator_type=SimulatorType.MUJOCO,
            physics_engine=PhysicsEngineType.MUJOCO_PHYSICS,
            rendering_backend=RenderingBackend.HEADLESS,
            gravity=gravity,
            timestep_ms=timestep_ms,
            seed=seed,
        )
    )
    return backend


def spawn(backend, name="r", model="primitive:box:0.1,0.1,0.1", position=(0, 0, 5), **kw):
    backend.spawn_robot(
        RobotConfig(
            name=name, robot_type=RobotType.CUSTOM, model_path=model, position=position, **kw
        )
    )


def yaw(degrees):
    half = math.radians(degrees) / 2
    return (0.0, 0.0, math.sin(half), math.cos(half))


def write_model(tmp_path, body, extra=""):
    path = tmp_path / "model.xml"
    path.write_text(f"<mujoco><worldbody>{body}</worldbody>{extra}</mujoco>")
    return str(path)


ONE_JOINT = (
    '<body name="base"><geom type="box" size=".05 .05 .05"/>'
    '<body name="link" pos="0 0 .2"><joint name="j" axis="0 1 0"/>'
    '<geom type="capsule" fromto="0 0 0 .3 0 0" size=".02" mass="1"/></body></body>'
)


# ---------------- D1: free-moving robots ----------------


def test_free_robot_coasts_on_every_axis():
    backend = make(WEIGHTLESS)
    spawn(backend)
    backend._data.qvel[:3] = 1.0
    backend.step(1000)
    state = backend.get_robot_state("r")
    assert state.linear_velocity == pytest.approx((1, 1, 1), abs=1e-9)
    assert state.position == pytest.approx((1, 1, 6), abs=1e-6)


def test_force_accelerates_free_robot_by_newtons_second_law():
    backend = make(WEIGHTLESS)
    spawn(backend, model="primitive:box:0.1,0.1,0.1:2.0")
    backend.apply_joint_force("r", "freejoint", 3.0)
    backend.step(1000)
    assert backend.get_robot_state("r").linear_velocity[0] == pytest.approx(1.5, rel=1e-6)


# ---------------- D2: camera field of view ----------------


@pytest.mark.parametrize("fov", [40.0, 60.0, 90.0])
@pytest.mark.parametrize("collision", [{"kind": "sphere", "radius": 0.3},
                                       {"kind": "box", "box": [0.4, 0.6, 0.5]}])  # fmt: skip
def test_ground_truth_box_matches_rendered_pixels(fov, collision):
    from src.models.manifest import SCHEMA_VERSION, ScenarioManifest
    from src.services.scenario_runner import ScenarioRunner

    r = math.sqrt(0.5)
    manifest = ScenarioManifest.model_validate(
        {
            "schema_version": SCHEMA_VERSION,
            "scenario_id": "fov",
            "world_id": "w",
            "seed": 1,
            "timestep_s": 0.001,
            "duration_s": 1.0,
            "entities": [
                {
                    "name": "cam_robot",
                    "entity_type": "robot",
                    "spawn": {"position": [0, 0, 2]},
                    "collision": {"kind": "sphere", "radius": 0.05},
                    "sensors": [
                        {
                            "sensor_id": "cam",
                            "sensor_type": "rgb",
                            "rate_hz": 30,
                            "frame_id": "cam",
                            # looks along world -x
                            "mount": {"quaternion_xyzw": [0, r, 0, r]},
                            "calibration": {"width": 320, "height": 240, "fov": fov},
                        }
                    ],
                },
                {
                    "name": "target",
                    "entity_type": "static",
                    "spawn": {"position": [-3, 0.4, 2.3]},
                    "collision": collision,
                },
            ],
        }
    )
    runner = ScenarioRunner.from_manifest(manifest)
    backend = runner._backend
    gid = [g for g in range(backend._model.ngeom) if "target" in backend._model.geom(g).name][0]
    backend._model.geom_rgba[gid] = [1, 0, 0, 1]
    (truth,) = runner.ground_truth()[runner.entity_ids["target"]]["bbox2d"].values()
    try:
        image = backend.get_camera_image("cam_robot", "cam", include_segmentation=True)
    except Exception as exc:  # no GL context
        pytest.skip(f"cannot render here: {exc}")
    rows, cols = np.nonzero(image["segmentation"][..., 0] == gid)
    seen = [cols.min(), rows.min(), cols.max() + 1, rows.max() + 1]
    assert seen == pytest.approx(truth, abs=1.5)


def test_camera_larger_than_default_buffer_renders():
    backend = make()
    spawn(backend)
    backend.attach_sensor(
        "r", CameraConfig("big", SensorType.RGB_CAMERA, "base", width=1280, height=720)
    )
    try:
        image = backend.get_camera_image("r", "big")
    except Exception as exc:
        if "framebuffer" in str(exc):
            raise
        pytest.skip(f"cannot render here: {exc}")
    assert image["rgb"].shape == (720, 1280, 3)


@pytest.mark.parametrize("distance, seen", [(5.0, True), (49.5, True), (50.5, False)])
def test_depth_is_infinite_where_nothing_is_seen(tmp_path, distance, seen):
    """A wall fills the left of the image; the far clipping plane is at 50 m."""
    body = (
        '<body name="base"><geom type="sphere" size=".01" pos="0 0 -1"/>'
        f'<geom type="box" size="1 200 200" pos="{distance + 1} 200 0"/></body>'
    )
    extra = '<statistic extent="1"/><visual><map znear=".01" zfar="50"/></visual>'
    backend = make()
    spawn(backend, model=write_model(tmp_path, body, extra), position=(0, 0, 0))
    backend._model.stat.extent = 1.0
    backend._model.vis.map.zfar = 50.0
    looks_along_x = (0.5, -0.5, -0.5, 0.5)
    backend.attach_sensor(
        "r",
        CameraConfig(
            "d", SensorType.DEPTH_CAMERA, "base", rotation=looks_along_x, width=64, height=48
        ),
    )
    backend._model.stat.extent = 1.0
    backend._model.vis.map.zfar = 50.0
    backend.enable_rendering()
    try:
        depth = backend.get_sensor_data("r", "d").raw_data["depth"]
    except RuntimeError as exc:
        pytest.skip(f"cannot render here: {exc}")
    assert depth.dtype == np.float32
    assert np.isinf(depth[:, 33:]).all()
    if seen:
        assert depth[:, :31] == pytest.approx(distance, rel=0.01)
    else:
        assert np.isinf(depth[:, :31]).all()


# ---------------- D3: sensor data that was dropped ----------------


@pytest.mark.parametrize(
    "message, error, says",
    [
        ("an OpenGL platform library has not been loaded", RuntimeError, "MUJOCO_GL"),
        ("something else", mujoco.FatalError, "something else"),
    ],
)
def test_no_display_says_what_to_set(monkeypatch, message, error, says):
    def no_renderer(*args, **kwargs):
        raise mujoco.FatalError(message)

    backend = make()
    spawn(backend)
    backend.enable_rendering()
    monkeypatch.setattr(mujoco, "Renderer", no_renderer)
    with pytest.raises(error, match=says):
        backend.render_frame()


def test_contact_sensor_reports_the_supporting_contact():
    backend = make()
    spawn(backend, position=(0, 0, 0.5))
    backend.attach_sensor("r", SensorConfig("touch", SensorType.CONTACT_SENSOR, "base"))
    assert backend.get_sensor_data("r", "touch").raw_data["in_contact"] is False
    backend.step(2000)
    reading = backend.get_sensor_data("r", "touch").raw_data
    assert reading["in_contact"] is True
    assert sum(c.force_magnitude for c in reading["contacts"]) == pytest.approx(9.81, rel=0.02)


def test_radar_is_refused_rather_than_empty():
    backend = make()
    spawn(backend)
    with pytest.raises(NotImplementedError, match="[Rr]adar"):
        backend.attach_sensor("r", SensorConfig("radar", SensorType.RADAR, "base"))


# ---------------- D4: manifest sizes ----------------


def test_manifest_box_has_the_requested_size():
    from src.models.manifest import EntitySpec
    from src.services.scenario_runner import _collision_model_path

    entity = EntitySpec.model_validate(
        {
            "name": "crate",
            "entity_type": "obstacle",
            "spawn": {"position": [0, 0, 3]},
            "collision": {"kind": "box", "box": [1.0, 2.0, 0.6]},
        }
    )
    backend = make()
    backend.spawn_object("crate", _collision_model_path(entity), (0, 0, 1), IDENTITY)
    assert 2 * backend._model.geom_size[-1] == pytest.approx([1.0, 2.0, 0.6])
    backend.step(3000)
    assert backend.get_object_state("crate").position[2] == pytest.approx(0.3, abs=0.005)


# ---------------- D5: LiDAR ----------------


@pytest.mark.parametrize("heading", [0, 90, 180, 270])
def test_lidar_turns_with_the_robot_and_ignores_its_own_body(heading):
    backend = make(WEIGHTLESS)
    spawn(backend, position=(0, 0, 1), rotation=yaw(heading))
    backend.spawn_object(
        "wall", "primitive:box:0.1,5,5", (3, 0, 1), IDENTITY, metadata={"static": True}
    )
    backend.attach_sensor("r", LidarConfig("l", SensorType.LIDAR, "base", num_beams=4))
    scan = backend.get_lidar_scan("r", "l")
    # The wall is 2.9 m away along world +x; beam k points at heading + 90k.
    facing = ((360 - heading) // 90) % 4
    assert scan["ranges"][facing] == pytest.approx(2.9, abs=1e-4)
    assert np.isinf(np.delete(scan["ranges"], facing)).all()
    assert scan["points"][facing] == pytest.approx([2.9, 0, 1], abs=1e-4)


def test_lidar_mount_rotation_is_applied():
    backend = make(WEIGHTLESS)
    spawn(backend, position=(0, 0, 1))
    r = math.sqrt(0.5)  # pitched down by 90 degrees: beam 0 looks at the floor
    backend.attach_sensor(
        "r", LidarConfig("l", SensorType.LIDAR, "base", num_beams=1, rotation=(0, r, 0, r))
    )
    assert backend.get_lidar_scan("r", "l")["ranges"][0] == pytest.approx(1.0, abs=1e-4)


# ---------------- D6: IMU ----------------


@pytest.mark.parametrize("interval", [1, 7, 50])
def test_imu_does_not_depend_on_read_interval(interval):
    backend = make()
    spawn(backend, position=(0, 0, 100))
    backend.attach_sensor("r", IMUConfig("imu", SensorType.IMU, "base"))
    for _ in range(4):
        backend.step(interval)
        assert backend.get_imu_data("r", "imu")["accel"] == pytest.approx((0, 0, 0), abs=1e-6)


def test_imu_at_rest_reads_gravity_on_the_first_read():
    backend = make()
    spawn(backend, position=(0, 0, 0.1))
    backend.attach_sensor("r", IMUConfig("imu", SensorType.IMU, "base"))
    backend.step(3000)
    assert backend.get_imu_data("r", "imu")["accel"] == pytest.approx((0, 0, 9.81), abs=0.02)


def test_imu_off_centre_feels_centripetal_acceleration():
    backend = make(WEIGHTLESS)
    spawn(backend)
    backend.attach_sensor("r", IMUConfig("imu", SensorType.IMU, "base", position=(0.5, 0, 0)))
    backend._data.qvel[5] = 4.0  # rad/s about z
    backend.step(1)
    reading = backend.get_imu_data("r", "imu")
    assert reading["gyro"] == pytest.approx((0, 0, 4), abs=1e-6)
    assert reading["accel"] == pytest.approx((-8, 0, 0), abs=1e-3)  # w^2 r


# ---------------- D7, D8: real-world model files ----------------


@pytest.mark.parametrize(
    "actuator",
    [
        '<motor name="m" joint="j" gear="5"/>',
        '<position name="m" joint="j" kp="400" dampratio="1"/>',
        '<velocity name="m" joint="j" kv="5"/>',
        '<motor joint="j"/>',
    ],
)
def test_model_with_its_own_actuator_reaches_target(tmp_path, actuator):
    backend = make()
    model = write_model(tmp_path, ONE_JOINT, f"<actuator>{actuator}</actuator>")
    spawn(backend, model=model, position=(0, 0, 1), fixed_base=True)
    backend.set_joint_target("r", "j", -0.8)
    backend.step(3000)
    state = backend.get_joint_state("r", "j")
    assert state["position"] == pytest.approx(-0.8, abs=0.02)
    assert state["velocity"] == pytest.approx(0, abs=0.01)


def test_raw_actuator_control(tmp_path):
    backend = make(WEIGHTLESS)
    model = write_model(
        tmp_path, ONE_JOINT, '<actuator><motor name="m" joint="j" gear="2"/></actuator>'
    )
    spawn(backend, model=model, position=(0, 0, 1), fixed_base=True)
    backend.set_actuator_control("r", "m", 0.5)
    backend.step(1)
    assert backend.get_joint_state("r", "j")["force"] == pytest.approx(1.0)
    assert backend.get_robot_info("r")["actuators"] == ["m"]
    with pytest.raises(KeyError, match="nope"):
        backend.set_actuator_control("r", "nope", 0.5)


def test_unnamed_bodies_and_joints_load(tmp_path):
    backend = make()
    model = write_model(
        tmp_path,
        '<body pos="0 0 1"><freejoint/><geom size=".1"/>'
        '<body pos=".2 0 0"><joint axis="0 1 0"/><geom size=".05"/></body>'
        '<body pos="-.2 0 0"><joint axis="0 1 0"/><geom size=".05"/></body></body>',
    )
    spawn(backend, "a", model)
    spawn(backend, "b", model, position=(3, 0, 5))
    backend.spawn_object("c", model, (6, 0, 5), IDENTITY)
    backend.step(10)
    joints = backend.get_robot_info("a")["joints"]
    assert len(joints) == len(set(joints)) == 3
    assert len(backend.get_robot_info("a")["actuated_joints"]) == 2  # not the free joint


def test_soft_body_loads_and_deforms(tmp_path):
    backend = make()
    model = write_model(
        tmp_path,
        '<body name="soft" pos="0 0 0"><flexcomp name="f" type="grid" count="3 3 3" '
        'spacing=".1 .1 .1" radius=".01" dim="3" mass="1"><edge equality="true"/>'
        "</flexcomp></body>",
    )
    spawn(backend, model=model, position=(0, 0, 0.5), fixed_base=True)
    before = backend._data.flexvert_xpos.copy()
    backend.step(200)
    assert backend._model.nflex == 1
    assert backend._model.nu == 0, "vertices must not be servo-controlled"
    assert np.isfinite(backend._data.flexvert_xpos).all()
    assert np.abs(backend._data.flexvert_xpos - before).max() > 0.01


# ---------------- D9: joint control ----------------


def test_arm_fixture_reaches_and_holds_target():
    backend = make()
    spawn(backend, model=ARM, position=(0, 0, 1), fixed_base=True)
    backend.set_joint_target("r", "elbow", 0.5)
    backend.step(3000)
    state = backend.get_joint_state("r", "elbow")
    assert state["position"] == pytest.approx(0.5, abs=0.02)
    assert state["velocity"] == pytest.approx(0, abs=1e-3)


def test_max_velocity_is_respected():
    backend = make(WEIGHTLESS)
    spawn(backend, model=ARM, position=(0, 0, 1), fixed_base=True)
    backend.set_joint_target("r", "elbow", 1.0, velocity=0.5)
    speeds = []
    for _ in range(100):
        backend.step(10)
        speeds.append(abs(backend.get_joint_state("r", "elbow")["velocity"]))
    assert max(speeds) <= 0.5 * 1.01
    assert backend.get_joint_state("r", "elbow")["position"] == pytest.approx(0.45, abs=0.05)
    backend.step(3000)
    assert backend.get_joint_state("r", "elbow")["position"] == pytest.approx(1.0, abs=0.01)


def test_max_force_is_respected_and_reported():
    backend = make()
    spawn(backend, model=ARM, position=(0, 0, 1), fixed_base=True)
    backend.set_joint_target("r", "elbow", 1.0, force=0.01)
    backend.step(1)
    assert backend.get_joint_state("r", "elbow")["force"] == pytest.approx(0.01)
    assert backend.get_robot_state("r").joint_forces["elbow"] == pytest.approx(0.01)


# ---------------- D10: spawning mid-run ----------------


def test_spawn_and_remove_keep_commands_and_forces():
    backend = make()
    spawn(backend, model=ARM, position=(0, 0, 1), fixed_base=True)
    spawn(backend, "free", position=(5, 0, 5))
    backend.set_joint_target("r", "elbow", 0.5, force=7.0)
    backend.apply_joint_force("free", "freejoint", 2.0)
    backend.step(2000)

    def commands():
        aid = backend._actuator_id("r_act_elbow")
        return (
            backend._data.ctrl[aid],
            *backend._model.actuator_forcerange[aid],
            backend.get_robot_state("free").joint_forces["freejoint"],
        )

    before = commands()
    assert before == pytest.approx((0.5, -7.0, 7.0, 2.0))
    spawn(backend, "late", position=(9, 0, 5))
    assert commands() == pytest.approx(before)
    backend.remove_robot("late")
    assert "late" not in backend.list_robots() and backend._model.nbody == 4
    assert commands() == pytest.approx(before)
    backend.step(500)
    assert backend.get_joint_state("r", "elbow")["position"] == pytest.approx(0.5, abs=0.02)


def test_spawn_keeps_domain_randomization():
    backend = make()
    backend.spawn_object("o", "primitive:box:0.1,0.1,0.1", (0, 0, 1), IDENTITY)
    backend.randomize_mass("o", (3, 4))
    backend.randomize_friction("o", (0.2, 0.3))
    backend.randomize_lighting((0.1, 0.2))

    def values():
        m = backend._model
        return m.body("o_root").mass[0], m.geom("o_geom").friction[0], m.light_diffuse[0, 0]

    before = values()
    spawn(backend, position=(3, 0, 1))
    assert values() == pytest.approx(before)


def test_reset_clears_commands():
    backend = make()
    spawn(backend, model=ARM, position=(0, 0, 1), fixed_base=True)
    backend.set_joint_target("r", "elbow", 0.5, velocity=0.1, force=3.0)
    backend.step(100)
    backend.reset()
    backend.step(1000)
    assert backend.get_joint_state("r", "elbow")["position"] == pytest.approx(0, abs=1e-3)


# ---------------- D11: geometry and seeds ----------------


@pytest.mark.parametrize("position", [(5, 0, 2), (0, -4, 1), (-3, 3, 6)])
def test_viewport_camera_is_where_it_was_put(position):
    backend = make()
    target = np.array([0.5, 0.2, 0.3])
    backend.set_camera_view(position, tuple(target))
    cam = backend._viewport_cam
    az, el = math.radians(cam.azimuth), math.radians(cam.elevation)
    forward = np.array([math.cos(el) * math.cos(az), math.cos(el) * math.sin(az), math.sin(el)])
    assert target - cam.distance * forward == pytest.approx(position)


def test_raycast_reports_the_surface_normal():
    backend = make()
    slanted = backend.raycast((0, 0, 5), (1, 0, -1))
    assert slanted["normal"] == pytest.approx((0, 0, 1))
    assert slanted["distance"] == pytest.approx(5 * math.sqrt(2))


def test_scale_is_applied_or_refused():
    backend = make()
    backend.spawn_object("o", "primitive:box:0.1,0.2,0.3", (0, 0, 1), IDENTITY, scale=3.0)
    assert backend._model.geom_size[-1] == pytest.approx([0.3, 0.6, 0.9])
    with pytest.raises(ValueError, match="scale"):
        backend.spawn_object("arm", ARM, (0, 0, 1), IDENTITY, scale=2.0)


def test_gps_and_thermal_work_without_a_seed():
    readings = []
    for _ in range(2):
        backend = make(seed=None)
        spawn(backend)
        backend.attach_sensor(
            "r", CameraConfig("t", SensorType.THERMAL_CAMERA, "base", width=8, height=6)
        )
        readings.append((backend.get_gps_data("r"), backend.get_thermal_image("r", "t")["image"]))
    assert readings[0][0] == readings[1][0]
    assert np.array_equal(readings[0][1], readings[1][1])


# ---------------- sensors ride on their parent link ----------------


def bent_arm(angle=math.pi / 2):
    """The arm with its elbow bent forward: the forearm's z axis is world +x."""
    backend = make(WEIGHTLESS)
    spawn(backend, name="arm", model=ARM, position=(0, 0, 1), fixed_base=True)
    joint = mujoco.mj_name2id(backend._model, mujoco.mjtObj.mjOBJ_JOINT, "arm_elbow")
    backend._data.qpos[backend._model.jnt_qposadr[joint]] = angle
    mujoco.mj_forward(backend._model, backend._data)
    return backend


@pytest.mark.parametrize("link", ["forearm_link", "arm/forearm_link"])
@pytest.mark.parametrize("angle", [0.0, 0.7, math.pi / 2])
def test_sensor_follows_its_link(link, angle):
    backend = bent_arm(angle)
    backend.attach_sensor("arm", SensorConfig("gps", SensorType.GPS, link, position=(0, 0, 0.3)))
    pose = backend.get_sensor_data("arm", "gps").metadata["pose_world"]
    # Elbow 0.1 above the base, then 0.3 along the turned forearm.
    expected = (0.3 * math.sin(angle), 0, 1.1 + 0.3 * math.cos(angle))
    assert pose["position"] == pytest.approx(expected, abs=1e-6)
    turn = (0, math.sin(angle / 2), 0, math.cos(angle / 2))
    assert pose["quaternion_xyzw"] == pytest.approx(turn, abs=1e-6)


def test_gps_reads_the_position_of_its_receiver():
    backend = bent_arm()
    config = SensorConfig("gps", SensorType.GPS, "forearm_link", position=(0, 0, 0.3))
    backend.attach_sensor("arm", config)
    backend.set_geo_origin(0.0, 0.0, 0.0)
    fix = backend.get_gps_data("arm", cep_m=0.0, sensor_name="gps")
    assert fix["alt"] == pytest.approx(1.1, abs=1e-6)
    assert fix["lon"] * 111_320 == pytest.approx(0.3, rel=0.01)
    assert backend.get_gps_data("arm", cep_m=0.0)["alt"] == pytest.approx(1.0)  # the base


def test_lidar_on_a_link_scans_from_that_link():
    backend = bent_arm()
    backend.attach_sensor(
        "arm",
        LidarConfig("l", SensorType.LIDAR, "forearm_link", position=(0, 0, 0.3), num_beams=1),
    )
    # Beam 0 is the forearm's x axis, which points down now.
    scan = backend.get_lidar_scan("arm", "l")
    assert scan["ranges"][0] == pytest.approx(1.1, abs=1e-4)
    assert scan["points"][0] == pytest.approx([0.3, 0, 0], abs=1e-4)


def test_imu_on_a_link_feels_that_link_turn():
    backend = bent_arm(0.0)
    for name, link in (("base", "base_link"), ("tip", "forearm_link")):
        config = IMUConfig(name, SensorType.IMU, link, position=(0, 0, 0.3))
        backend.attach_sensor("arm", config)
    backend._data.qvel[:] = 2.0  # the elbow is the only joint
    mujoco.mj_forward(backend._model, backend._data)
    assert backend.get_imu_data("arm", "base")["gyro"] == pytest.approx((0, 0, 0), abs=1e-6)
    tip = backend.get_imu_data("arm", "tip")
    assert tip["gyro"] == pytest.approx((0, 2, 0), abs=1e-6)
    assert tip["accel"][2] == pytest.approx(-(2.0**2) * 0.3, abs=1e-6)  # w^2 r, inward


def test_thermal_camera_on_a_link_sees_the_rest_of_the_robot():
    backend = bent_arm(0.0)
    # Carried by the forearm one metre in front of the arm, looking back at its base.
    config = CameraConfig("tip", SensorType.THERMAL_CAMERA, "forearm_link", position=(1, 0, -0.1),
                          rotation=(0.5, 0.5, 0.5, 0.5), width=21, height=21, fov=30.0)  # fmt: skip
    backend.attach_sensor("arm", config)
    image = backend.get_thermal_image("arm", "tip")["image"]
    assert image[10, 10] == pytest.approx(33.9, abs=1.0)  # the base, at 35 C
    assert image[10, 0] == pytest.approx(20.0, abs=1.0)  # beside it


def test_every_link_of_a_robot_is_warm():
    backend = bent_arm(0.0)
    backend.attach_sensor(
        "__world__",
        CameraConfig("t", SensorType.THERMAL_CAMERA, "", position=(1, 0, 1.2),
                     rotation=(0.5, 0.5, 0.5, 0.5), width=21, height=21, fov=10.0),
    )  # fmt: skip
    assert backend.get_thermal_image("__world__", "t")["image"][10, 10] > 30  # the forearm


def test_camera_moves_with_its_link():
    backend = bent_arm(0.0)
    backend.attach_sensor(
        "arm", CameraConfig("c", SensorType.RGB_CAMERA, "forearm_link", position=(0, 0, 0.3))
    )
    before = backend._data.cam("arm_c_cam").xpos.copy()
    backend.set_joint_target("arm", "elbow", 1.0)
    backend.step(3000)
    angle = backend.get_joint_state("arm", "elbow")["position"]
    after = backend._data.cam("arm_c_cam").xpos
    assert before == pytest.approx([0, 0, 1.4], abs=1e-6)
    assert angle > 0.9
    assert after == pytest.approx([0.3 * math.sin(angle), 0, 1.1 + 0.3 * math.cos(angle)], abs=1e-6)


@pytest.mark.parametrize("kind", [SensorType.RGB_CAMERA, SensorType.LIDAR, SensorType.GPS])
def test_unknown_link_is_refused_and_named(kind):
    backend = bent_arm()
    with pytest.raises(ValueError, match="no link 'wrist'.*base_link, forearm_link"):
        backend.attach_sensor("arm", SensorConfig("s", kind, "wrist"))
    with pytest.raises(KeyError):
        backend.get_sensor_data("arm", "s")
    assert backend._model.ncam == 0


@pytest.mark.parametrize("name", ["", "base", "base_link", "root", "r", "r/base", "robot/base"])
def test_root_link_goes_by_its_usual_names(name):
    backend = make()
    spawn(backend, position=(1, 2, 3))
    backend.attach_sensor("r", SensorConfig("s", SensorType.GPS, name))
    pose = backend.get_sensor_data("r", "s").metadata["pose_world"]
    assert pose["position"] == pytest.approx((1, 2, 3))


def test_link_called_base_wins_over_the_root(tmp_path):
    model = write_model(
        tmp_path,
        '<body name="chassis"><geom size=".1"/>'
        '<body name="base" pos="0 0 1"><geom size=".1"/></body></body>',
    )
    backend = make()
    spawn(backend, model=model, position=(0, 0, 0))
    backend.attach_sensor("r", SensorConfig("s", SensorType.GPS, "base"))
    pose = backend.get_sensor_data("r", "s").metadata["pose_world"]
    assert pose["position"][2] == pytest.approx(1.0)


def test_removing_a_robot_removes_its_sensors():
    backend = bent_arm()
    backend.attach_sensor("arm", CameraConfig("c", SensorType.RGB_CAMERA, "forearm_link"))
    backend.remove_robot("arm")
    with pytest.raises(KeyError):
        backend.get_sensor_data("arm", "c")
    assert backend._model.ncam == 0


def test_manifest_sensor_on_a_link_is_recorded_with_its_pose(tmp_path):
    import json

    from src.models.manifest import SCHEMA_VERSION, ScenarioManifest
    from src.services.recorder import RoboRecoRecorder
    from src.services.scenario_runner import ScenarioRunner

    reader = pytest.importorskip("mcap.reader")

    def manifest(link):
        sensor = {"sensor_id": "gps", "sensor_type": "gps", "rate_hz": 10, "frame_id": "gps"}
        sensor["mount"] = {"parent_frame": link, "position": [0, 0, 0.3]}
        arm = {"name": "arm", "entity_type": "robot", "spawn": {"position": [0, 0, 1]}}
        arm["collision"] = {"kind": "mesh", "mesh_ref": ARM}
        return ScenarioManifest.model_validate(
            {
                "schema_version": SCHEMA_VERSION,
                "scenario_id": "arm",
                "world_id": "w",
                "seed": 1,
                "timestep_s": 0.001,
                "duration_s": 1.0,
                "entities": [{**arm, "sensors": [sensor]}],
            }
        )

    source = manifest("arm/forearm_link")
    runner = ScenarioRunner.from_manifest(source)
    path = tmp_path / "arm.mcap"
    with RoboRecoRecorder(str(path), manifest=source, calibrations=runner.calibrations()) as rec:
        rec.record_session()
        rec.record_sensor("arm/gps", runner._backend.get_sensor_data("arm", "gps"), 0)
    with open(path, "rb") as f:
        (message,) = [
            json.loads(m.data)
            for _, c, m in reader.make_reader(f).iter_messages()
            if c.topic == "/roboreco/sensors/arm/gps"
        ]
    text = json.dumps(message)
    assert "pose_world" in text
    pose = message.get("pose_world") or message["payload"]["pose_world"]
    assert pose["position"] == pytest.approx([0, 0, 1.4], abs=1e-3)

    with pytest.raises(ValueError, match="no link 'arm/wrist'"):
        ScenarioRunner.from_manifest(manifest("arm/wrist"))
