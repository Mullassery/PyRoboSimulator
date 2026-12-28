"""Features that used to answer with made-up data must use real input or refuse."""

import builtins
import io
import json

import numpy as np
import pytest
from PIL import Image

from src.data import DatasetFormat, SyntheticDatasetGenerator
from src.mission import MissionExecutor, MissionPlanner, MissionStatus, TaskStatus
from src.realtoism import ExecutionLogConverter, RosBagParser
from src.simulators import MockBackend

SPEC = {
    "tasks": [
        {"id": "a", "action": "navigate", "parameters": {"goal": "door"}},
        {"id": "b", "action": "pick", "dependencies": ["a"]},
    ]
}


class TestRosBags:
    def write_bag(self, path, kind):
        rosbag1 = pytest.importorskip("rosbags.rosbag1")
        rosbag2 = pytest.importorskip("rosbags.rosbag2")
        from rosbags.typesys import Stores, get_typestore

        store = get_typestore(Stores.ROS1_NOETIC if kind == "ros1" else Stores.ROS2_HUMBLE)
        t = store.types
        ros1 = {"seq": 0} if kind == "ros1" else {}

        def header(i):
            stamp = t["builtin_interfaces/msg/Time"](sec=100 + i, nanosec=0)
            return t["std_msgs/msg/Header"](stamp=stamp, frame_id="odom", **ros1)

        def vec(x, y, z):
            return t["geometry_msgs/msg/Vector3"](x=x, y=y, z=z)

        quat = t["geometry_msgs/msg/Quaternion"](x=0.0, y=0.0, z=0.0, w=1.0)
        point = t["geometry_msgs/msg/Point"]
        cov = np.zeros(36)

        def odom(i):
            pose = t["geometry_msgs/msg/Pose"](
                position=point(x=2.0 * i, y=1.0, z=0.0), orientation=quat
            )
            twist = t["geometry_msgs/msg/Twist"](
                linear=vec(2.0, 0.0, 0.0), angular=vec(0.0, 0.0, 0.0)
            )
            return t["nav_msgs/msg/Odometry"](
                header=header(i),
                child_frame_id="base",
                pose=t["geometry_msgs/msg/PoseWithCovariance"](pose=pose, covariance=cov),
                twist=t["geometry_msgs/msg/TwistWithCovariance"](twist=twist, covariance=cov),
            )

        def imu(i):
            c = np.zeros(9)
            return t["sensor_msgs/msg/Imu"](
                header=header(i),
                orientation=quat,
                orientation_covariance=c,
                angular_velocity=vec(0.0, 0.0, 0.5),
                angular_velocity_covariance=c,
                linear_acceleration=vec(0.0, 0.0, 9.81),
                linear_acceleration_covariance=c,
            )

        if kind == "ros1":
            writer, dump = rosbag1.Writer(path), store.serialize_ros1
        else:
            plugin = rosbag2.StoragePlugin.MCAP if kind == "mcap" else rosbag2.StoragePlugin.SQLITE3
            writer = rosbag2.Writer(path, version=9, storage_plugin=plugin)
            dump = store.serialize_cdr
        with writer:
            for topic, msgtype, make in (
                ("/state", "nav_msgs/msg/Odometry", odom),  # topic name gives no hint
                ("/imu/data", "sensor_msgs/msg/Imu", imu),
            ):
                connection = writer.add_connection(topic, msgtype, typestore=store)
                for i in range(5):
                    writer.write(connection, (100 + i) * 10**9, bytes(dump(make(i), msgtype)))
        return path

    @pytest.mark.parametrize("kind", ["ros1", "sqlite", "mcap"])
    def test_reads_what_is_in_the_bag(self, tmp_path, kind):
        path = self.write_bag(tmp_path / ("run.bag" if kind == "ros1" else "run"), kind)
        parser = RosBagParser()
        for _ in range(2):  # parsing again must not add to the first result
            metadata = parser.parse_rosbag(str(path))
            assert metadata.topics == {"/state": 5, "/imu/data": 5}
            assert metadata.message_count == 10
            assert metadata.duration_sec == pytest.approx(4.0, abs=1e-6)
            assert [p.position for p in parser.get_poses()] == [
                (2.0 * i, 1.0, 0.0) for i in range(5)
            ]
            assert parser.get_poses()[0].velocity == (2.0, 0.0, 0.0)
            assert [m.linear_acceleration[2] for m in parser.get_imu_data()] == [9.81] * 5

    def test_missing_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            RosBagParser().parse_rosbag(str(tmp_path / "nope.bag"))
        with pytest.raises(FileNotFoundError):
            ExecutionLogConverter().convert_rosbag_to_narrative(str(tmp_path / "nope.bag"))

    def test_unreadable_file(self, tmp_path):
        pytest.importorskip("rosbags")
        path = tmp_path / "bad.bag"
        path.write_bytes(b"not a bag")
        with pytest.raises(ValueError, match="Cannot read"):
            RosBagParser().parse_rosbag(str(path))

    def test_missing_library(self, tmp_path, monkeypatch):
        path = tmp_path / "a.bag"
        path.write_bytes(b"")
        real = builtins.__import__

        def fake(name, *args, **kwargs):
            if name.startswith("rosbags"):
                raise ImportError(name)
            return real(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake)
        parser = RosBagParser()
        with pytest.raises(ImportError, match="pip install rosbags"):
            parser.parse_rosbag(str(path))
        assert parser.get_poses() == []


class TestMissions:
    def test_sentence_needs_a_parser(self):
        with pytest.raises(NotImplementedError, match="plan_from_spec"):
            MissionPlanner().plan_from_natural_language("water the plants", "r", "home", "x")

    def test_parser_decides_the_tasks(self):
        planner = MissionPlanner(parser=lambda s: [{"action": "water", "name": s}])
        plan = planner.plan_from_natural_language("water the plants", "r", "home", "x")
        assert [(t.action, t.name) for t in plan.tasks] == [("water", "water the plants")]
        with pytest.raises(ValueError, match="No tasks"):
            MissionPlanner(parser=lambda s: []).plan_from_natural_language("?", "r", "h", "x")

    def run(self, handlers, spec=SPEC):
        plan = MissionPlanner().plan_from_spec(spec, "r")
        executor = MissionExecutor(MockBackend(), handlers)
        executor.execute_plan(plan)
        return plan, executor

    def test_nothing_completes_without_handlers(self):
        plan, executor = self.run({})
        assert [t.status for t in plan.tasks] == [TaskStatus.FAILED, TaskStatus.SKIPPED]
        assert "navigate" in plan.tasks[0].error
        assert executor.get_status()["status"] == "failed"

    def test_handlers_do_the_work(self):
        calls = []

        def handler(backend, robot, task):
            calls.append((robot, task.task_id))
            return {"error_m": 0.1}

        plan, executor = self.run({"navigate": handler, "pick": handler})
        assert calls == [("r", "a"), ("r", "b")]
        assert plan.tasks[0].result == {"success": True, "error_m": 0.1}
        assert executor.get_status()["status"] == "completed"

    def test_dependencies_order_the_tasks(self):
        order = []
        spec = {"tasks": list(reversed(SPEC["tasks"]))}
        work = lambda backend, robot, task: order.append(task.task_id)  # noqa: E731
        self.run({"navigate": work, "pick": work}, spec)
        assert order == ["a", "b"]

    def test_unknown_dependency_and_empty_plan_do_not_complete(self):
        work = lambda *_: None  # noqa: E731
        spec = {"tasks": [{"id": "a", "action": "go", "dependencies": ["typo"]}]}
        assert self.run({"go": work}, spec)[1].get_status()["status"] == "failed"
        assert self.run({}, {"tasks": []})[1].get_status()["status"] == "failed"

    def test_pause_resume_and_abort(self):
        box = {}
        plan = MissionPlanner().plan_from_spec(SPEC, "r")
        box["x"] = MissionExecutor(
            MockBackend(), {"navigate": lambda *_: box["x"].pause(), "pick": lambda *_: None}
        )
        box["x"].execute_plan(plan)
        assert box["x"].get_status()["status"] == MissionStatus.PAUSED.value
        assert plan.tasks[1].status == TaskStatus.PENDING
        box["x"].resume()
        assert box["x"].get_status()["status"] == "completed"

        plan, _ = self.run({"navigate": lambda *_: None})
        executor = MissionExecutor(MockBackend(), {"navigate": lambda *_: executor.abort()})
        plan = MissionPlanner().plan_from_spec(SPEC, "r")
        executor.execute_plan(plan)
        assert executor.get_status()["status"] == "aborted"
        assert plan.tasks[1].status == TaskStatus.PENDING


def png(width, height):
    out = io.BytesIO()
    Image.new("RGB", (width, height)).save(out, format="PNG")
    return out.getvalue()


class TestDatasets:
    BOX = {"class": "crate", "bbox": [20, 10, 60, 40]}

    def test_unlabelled_frames_are_refused(self):
        data = {"frames": [{"rgb": png(8, 8)}]}
        with pytest.raises(ValueError, match="bounding_boxes"):
            SyntheticDatasetGenerator().generate_dataset(data)
        data["frames"][0]["bounding_boxes"] = []
        assert SyntheticDatasetGenerator().generate_dataset(data).annotations_count == 0
        for option in ("keypoints", "segmentation"):
            with pytest.raises(ValueError, match=option):
                SyntheticDatasetGenerator().generate_dataset(data, **{f"include_{option}": True})

    def test_recorded_labels_win_over_the_model(self):
        frames = [
            {"rgb": png(8, 8), "bounding_boxes": [self.BOX], "segmentation": b"s"},
            {"rgb": png(8, 8)},
        ]
        generator = SyntheticDatasetGenerator(
            detector=lambda image: [], segmenter=lambda image: {"segmentation": b"model"}
        )
        dataset = generator.generate_dataset({"frames": frames}, include_segmentation=True)
        assert [f.bounding_boxes for f in dataset.frames] == [[self.BOX], []]
        assert [f.segmentation for f in dataset.frames] == [b"s", b"model"]

    def test_exports_are_correct(self, tmp_path):
        generator = SyntheticDatasetGenerator()
        frame = {"rgb": png(200, 100), "bounding_boxes": [self.BOX]}
        dataset = generator.generate_dataset({"frames": [frame]}, DatasetFormat.COCO)
        generator.export_coco(dataset, str(tmp_path / "coco.json"))
        coco = json.loads((tmp_path / "coco.json").read_text())
        assert (coco["images"][0]["width"], coco["images"][0]["height"]) == (200, 100)
        assert coco["categories"] == [{"id": 1, "name": "crate"}]
        assert coco["annotations"][0]["bbox"] == [20, 10, 40, 30]
        assert coco["annotations"][0]["area"] == 1200

        generator.export_yolo(dataset, str(tmp_path / "yolo"))
        row = (tmp_path / "yolo" / "frame_000000.txt").read_text().split()
        assert [float(v) for v in row] == pytest.approx([0, 0.2, 0.25, 0.2, 0.3])
        assert (tmp_path / "yolo" / "classes.txt").read_text() == "crate\n"

    def test_tfrecord_says_it_is_missing(self, tmp_path):
        generator = SyntheticDatasetGenerator()
        dataset = generator.generate_dataset({"frames": []})
        with pytest.raises(NotImplementedError):
            generator.export_tfrecord(dataset, str(tmp_path / "x"))
