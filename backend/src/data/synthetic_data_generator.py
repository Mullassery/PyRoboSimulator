"""Synthetic Data Generation for PyRoboSimulator - Phase 4.4.

Generates annotated datasets from simulations for training perception models.
Labels come from the recording (the simulator knows what it drew) or from a
model the application supplies; none are made up. Exports COCO and YOLO.
"""

import io
import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image

logger = logging.getLogger(__name__)


class DatasetFormat(Enum):
    """Supported dataset export formats."""

    COCO = "coco"  # COCO JSON format
    YOLO = "yolo"  # YOLO text format
    POINT_CLOUD = "point_cloud"  # PLY/PCD format
    TFRECORD = "tfrecord"  # TensorFlow records
    CUSTOM = "custom"


@dataclass
class AnnotatedFrame:
    """Annotated simulation frame."""

    frame_id: int
    timestamp: float
    rgb_image: bytes  # PNG encoded
    depth_image: Optional[bytes] = None
    segmentation: Optional[bytes] = None
    point_cloud: Optional[bytes] = None
    #: {"class": name, "bbox": [x1, y1, x2, y2] in pixels, ...}
    bounding_boxes: List[Dict[str, Any]] = None
    keypoints: List[Dict[str, Any]] = None
    instance_masks: Optional[bytes] = None
    metadata: Dict[str, Any] = None

    def image_size(self) -> Tuple[int, int]:
        """Width and height in pixels, read from the image."""
        try:
            with Image.open(io.BytesIO(self.rgb_image)) as image:
                return image.size
        except OSError as exc:
            raise ValueError(f"frame {self.frame_id} has no readable image") from exc


@dataclass
class Dataset:
    """Generated synthetic dataset."""

    dataset_id: str
    name: str
    description: str
    frames: List[AnnotatedFrame]
    format: DatasetFormat
    scene_info: Dict[str, Any]
    annotations_count: int
    creation_timestamp: float


class SyntheticDatasetGenerator:
    """Generates annotated synthetic datasets from simulations."""

    def __init__(
        self,
        detector: Optional[Callable[[bytes], List[Dict[str, Any]]]] = None,
        keypoint_detector: Optional[Callable[[bytes], List[Dict[str, Any]]]] = None,
        segmenter: Optional[Callable[[bytes], Dict[str, bytes]]] = None,
    ):
        """Initialize generator.

        The models label frames that carry no labels of their own.

        Args:
            detector: PNG image -> bounding boxes
            keypoint_detector: PNG image -> keypoints
            segmenter: PNG image -> {"segmentation": ..., "instance_masks": ...}
        """
        self._dataset_counter = 0
        self._detector = detector
        self._keypoint_detector = keypoint_detector
        self._segmenter = segmenter

    @staticmethod
    def _labels(
        index: int, frame: Dict[str, Any], key: str, model: Optional[Callable[[bytes], Any]]
    ) -> Any:
        if frame.get(key) is not None:
            return frame[key]
        if model is None:
            raise ValueError(
                f"frame {index} has no '{key}' and no model was given to "
                f"SyntheticDatasetGenerator to produce them"
            )
        return model(frame.get("rgb", b""))

    def generate_dataset(
        self,
        mission_execution_data: Dict[str, Any],
        format: DatasetFormat = DatasetFormat.COCO,
        include_depth: bool = True,
        include_segmentation: bool = False,
        include_keypoints: bool = False,
        sample_rate: int = 1,  # Sample every Nth frame
    ) -> Dataset:
        """Generate annotated dataset from mission execution.

        Args:
            mission_execution_data: Recorded mission data. Each entry of
                "frames" has "rgb" (PNG) and "bounding_boxes", and optionally
                "depth", "point_cloud", "keypoints", "segmentation" and
                "instance_masks"
            format: Export format
            include_depth: Include depth images
            include_segmentation: Include segmentation
            include_keypoints: Include keypoint annotations
            sample_rate: Frame sampling rate (every Nth frame)

        Returns:
            Annotated dataset

        Raises:
            ValueError: If a requested label is neither recorded nor
                obtainable from a model
        """
        self._dataset_counter += 1

        dataset_id = f"dataset_{self._dataset_counter}"

        logger.info(f"Generating dataset {dataset_id} in {format.value} format")

        frames = []

        # Process recorded frames
        recorded_frames = mission_execution_data.get("frames", [])

        for i, frame_data in enumerate(recorded_frames):
            if i % sample_rate != 0:
                continue

            detections = self._labels(i, frame_data, "bounding_boxes", self._detector)
            keypoints = (
                self._labels(i, frame_data, "keypoints", self._keypoint_detector)
                if include_keypoints
                else None
            )
            segmentation_data: Dict[str, Any] = {}
            if include_segmentation:
                found = self._labels(i, frame_data, "segmentation", self._segmenter)
                recorded = frame_data.get("segmentation") is not None
                segmentation_data = frame_data if recorded else found

            # Create annotated frame
            annotated_frame = AnnotatedFrame(
                frame_id=i,
                timestamp=frame_data.get("timestamp", 0.0),
                rgb_image=frame_data.get("rgb", b""),
                depth_image=frame_data.get("depth") if include_depth else None,
                segmentation=segmentation_data.get("segmentation"),
                point_cloud=frame_data.get("point_cloud"),
                bounding_boxes=detections,
                keypoints=keypoints,
                instance_masks=segmentation_data.get("instance_masks"),
                metadata={
                    "robot_pose": frame_data.get("robot_pose"),
                    "environment": mission_execution_data.get("environment"),
                    "weather": mission_execution_data.get("weather"),
                },
            )

            frames.append(annotated_frame)

        # Create dataset
        dataset = Dataset(
            dataset_id=dataset_id,
            name="Mission Dataset",
            description=f"Synthetic data from mission {mission_execution_data.get('mission_id')}",
            frames=frames,
            format=format,
            scene_info=mission_execution_data.get("scene_info", {}),
            annotations_count=sum(len(f.bounding_boxes or []) for f in frames),
            creation_timestamp=time.time(),
        )

        logger.info(
            f"Generated dataset with {len(frames)} frames, "
            f"{dataset.annotations_count} annotations"
        )

        return dataset

    @staticmethod
    def _classes(dataset: Dataset) -> List[str]:
        """Class names in the dataset, in the order of their ids."""
        return sorted({b["class"] for f in dataset.frames for b in f.bounding_boxes or []})

    def export_coco(self, dataset: Dataset, output_path: str) -> None:
        """Export dataset in COCO format.

        Args:
            dataset: Dataset to export
            output_path: Output file path
        """
        import json

        category_ids = {name: i for i, name in enumerate(self._classes(dataset), start=1)}
        coco_data: Dict[str, Any] = {
            "info": {
                "description": dataset.description,
                "version": "1.0",
                "year": 2026,
            },
            "licenses": [{"id": 1, "name": "CC0"}],
            "images": [],
            "annotations": [],
            "categories": [{"id": i, "name": name} for name, i in category_ids.items()],
        }

        annotation_id = 1

        for frame in dataset.frames:
            width, height = frame.image_size()
            coco_data["images"].append(
                {
                    "id": frame.frame_id,
                    "file_name": f"frame_{frame.frame_id:06d}.png",
                    "height": height,
                    "width": width,
                }
            )

            # Add annotations (bounding boxes)
            for bbox in frame.bounding_boxes or []:
                x1, y1, x2, y2 = bbox["bbox"]
                coco_data["annotations"].append(
                    {
                        "id": annotation_id,
                        "image_id": frame.frame_id,
                        "category_id": category_ids[bbox["class"]],
                        # COCO boxes are corner and size
                        "bbox": [x1, y1, x2 - x1, y2 - y1],
                        "area": bbox.get("area", (x2 - x1) * (y2 - y1)),
                        "iscrowd": 0,
                    }
                )

                annotation_id += 1

        with open(output_path, "w") as f:
            json.dump(coco_data, f, indent=2)

        logger.info(f"Exported COCO dataset to {output_path}")

    def export_yolo(self, dataset: Dataset, output_dir: str) -> None:
        """Export dataset in YOLO format.

        Args:
            dataset: Dataset to export
            output_dir: Output directory
        """
        import os

        os.makedirs(output_dir, exist_ok=True)

        class_names = self._classes(dataset)
        with open(f"{output_dir}/classes.txt", "w") as f:
            f.writelines(f"{name}\n" for name in class_names)

        # YOLO format: one text file per image with normalized bounding boxes
        for frame in dataset.frames:
            width, height = frame.image_size()
            filename = f"{output_dir}/frame_{frame.frame_id:06d}.txt"

            with open(filename, "w") as f:
                for bbox in frame.bounding_boxes or []:
                    x1, y1, x2, y2 = bbox["bbox"]
                    cx = (x1 + x2) / 2 / width
                    cy = (y1 + y2) / 2 / height
                    w = (x2 - x1) / width
                    h = (y2 - y1) / height
                    class_id = class_names.index(bbox["class"])
                    f.write(f"{class_id} {cx} {cy} {w} {h}\n")

        logger.info(f"Exported YOLO dataset to {output_dir}")

    def export_tfrecord(self, dataset: Dataset, output_path: str) -> None:
        """Not available: TFRecord export is not implemented."""
        raise NotImplementedError(
            "TFRecord export is not implemented; use export_coco() or export_yolo()."
        )

    def get_dataset_statistics(self, dataset: Dataset) -> Dict[str, Any]:
        """Get dataset statistics.

        Args:
            dataset: Dataset to analyze

        Returns:
            Statistics dictionary
        """
        all_classes = {}

        for frame in dataset.frames:
            for bbox in frame.bounding_boxes or []:
                cls = bbox["class"]
                all_classes[cls] = all_classes.get(cls, 0) + 1

        return {
            "total_frames": len(dataset.frames),
            "total_annotations": dataset.annotations_count,
            "class_distribution": all_classes,
            "avg_annotations_per_frame": (
                dataset.annotations_count / len(dataset.frames) if dataset.frames else 0
            ),
            "has_depth": any(f.depth_image for f in dataset.frames),
            "has_segmentation": any(f.segmentation for f in dataset.frames),
            "has_keypoints": any(f.keypoints for f in dataset.frames),
        }
