"""Geometry shared by the point-agent engine: walls, rays and routes.

Everything solid is an axis-aligned box. A set of boxes is a pair of float
arrays ``(lo, hi)`` holding opposite corners, one row per box.
"""

import heapq
import math
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

import numpy as np

Boxes = Tuple[np.ndarray[Any, Any], np.ndarray[Any, Any]]
Point2 = Tuple[float, float]

NO_BOXES: Boxes = (np.empty((0, 3)), np.empty((0, 3)))

#: Kept between a route's corners and the walls it goes around (metres).
_CORNER_CLEARANCE = 1.0


def boxes_from_obstacles(obstacles: Sequence[dict[str, Any]]) -> Boxes:
    """Boxes for engine obstacles, whose ``position`` is the box's centre."""
    if not obstacles:
        return NO_BOXES
    centre = np.array([[o["position"][k] for k in "xyz"] for o in obstacles], dtype=float)
    half = np.array([[o["size"][k] for k in "xyz"] for o in obstacles], dtype=float) / 2.0
    return centre - half, centre + half


def grow(boxes: Boxes, margin: float) -> Boxes:
    """Boxes enlarged by ``margin`` on every side."""
    return boxes[0] - margin, boxes[1] + margin


def containing_box(boxes: Boxes, x: float, y: float) -> Optional[int]:
    """Index of a box whose footprint strictly contains the point."""
    lo, hi = boxes
    inside = (lo[:, 0] < x) & (x < hi[:, 0]) & (lo[:, 1] < y) & (y < hi[:, 1])
    hits = np.flatnonzero(inside)
    return int(hits[0]) if len(hits) else None


def slide_along(boxes: Boxes, axis: int, old: float, new: float, other: float) -> Any:
    """Move one coordinate from ``old`` toward ``new``, stopping at a wall.

    Checks everything passed on the way, so a long step cannot jump through a
    wall. ``other`` is the coordinate that stays put. Returns the coordinate
    reached and the index of the box in the way (None if the way was free).
    """
    lo, hi = boxes
    beside = (lo[:, 1 - axis] < other) & (other < hi[:, 1 - axis])
    if new > old:
        crossed = np.flatnonzero(beside & (old <= lo[:, axis]) & (lo[:, axis] < new))
        if len(crossed):
            box = int(crossed[np.argmin(lo[crossed, axis])])
            return float(lo[box, axis]), box
    elif new < old:
        crossed = np.flatnonzero(beside & (old >= hi[:, axis]) & (hi[:, axis] > new))
        if len(crossed):
            box = int(crossed[np.argmax(hi[crossed, axis])])
            return float(hi[box, axis]), box
    return new, None


def boxes_nearby(
    boxes: Boxes, old: np.ndarray[Any, Any], new: np.ndarray[Any, Any]
) -> np.ndarray[Any, Any]:
    """For each move (n, 2): could it touch any box? Cheap, may say yes too often."""
    lo, hi = boxes[0][None, :, :2], boxes[1][None, :, :2]
    first, last = np.minimum(old, new)[:, None], np.maximum(old, new)[:, None]
    return np.asarray(((first <= hi) & (last >= lo)).all(axis=2).any(axis=1))


def close_pairs(positions: np.ndarray[Any, Any], reach: float) -> np.ndarray[Any, Any]:
    """Index pairs (i < j, in order) that may be within ``reach`` of each other."""
    if len(positions) < 2:
        return np.empty((0, 2), dtype=int)
    order = np.argsort(positions[:, 0], kind="stable")
    x = positions[order, 0]
    stop = np.searchsorted(x, x + reach, side="right")
    counts = stop - np.arange(len(x)) - 1  # how many follow within reach along x
    first = np.repeat(np.arange(len(x)), counts)
    offset = np.arange(len(first)) - np.repeat(np.cumsum(counts) - counts, counts)
    a, b = order[first], order[first + 1 + offset]
    near = np.abs(positions[a, 1] - positions[b, 1]) <= reach
    pairs = np.sort(np.column_stack([a[near], b[near]]), axis=1)
    return pairs[np.lexsort((pairs[:, 1], pairs[:, 0]))]


def clear_segments(
    boxes: Boxes, start: np.ndarray[Any, Any], ends: np.ndarray[Any, Any]
) -> np.ndarray[Any, Any]:
    """For each end point (n, 2): is the straight way from ``start`` free?

    ``start`` is one point, or one per end point.
    """
    lo, hi = boxes[0], boxes[1]
    if not len(lo):
        return np.ones(len(ends), dtype=bool)
    start = np.broadcast_to(start, ends.shape)
    first: Any = 0.0  # share of the way at which a line is inside, on both axes
    last: Any = 1.0
    # Parallel to an axis the shares are infinite: always or never between that
    # pair of faces. Along a face they are NaN, which compares as not crossing.
    with np.errstate(divide="ignore", invalid="ignore"):
        for axis in (0, 1):
            origin = start[:, axis, None]
            delta = ends[:, axis, None] - origin
            a, b = (lo[:, axis] - origin) / delta, (hi[:, axis] - origin) / delta
            first = np.maximum(first, np.minimum(a, b))
            last = np.minimum(last, np.maximum(a, b))
        return np.asarray(~(first < last - 1e-12).any(axis=1))


class RoutePlanner:
    """Shortest routes around boxes, over the corners one can turn at."""

    def __init__(self, walls: Boxes, bounds: Tuple[float, float, float, float]):
        """Prepare routes for ``walls``, already grown by the traveller's radius."""
        self.walls = walls
        lo, hi = grow(walls, _CORNER_CLEARANCE)
        x_min, x_max, y_min, y_max = bounds
        corners = [
            (x, y)
            for box in range(len(lo))
            for x in (lo[box, 0], hi[box, 0])
            for y in (lo[box, 1], hi[box, 1])
            if x_min <= x <= x_max and y_min <= y <= y_max and containing_box(walls, x, y) is None
        ]
        self.corners = np.array(corners, dtype=float).reshape(-1, 2)
        self._visible = [clear_segments(walls, corner, self.corners) for corner in self.corners]

    def can_see(self, start: Point2, end: Point2) -> bool:
        """Is the straight way between two points free?"""
        return bool(clear_segments(self.walls, np.array(start), np.array([end]))[0])

    def route(self, start: Point2, goal: Point2) -> Optional[List[Point2]]:
        """Turning points followed by the goal, or None if there is no way."""
        origin, target = np.array(start, dtype=float), np.array(goal, dtype=float)
        if self.can_see(start, goal):
            return [goal]
        if not len(self.corners):
            return None
        from_start = clear_segments(self.walls, origin, self.corners)
        to_goal = clear_segments(self.walls, target, self.corners)
        left = np.linalg.norm(self.corners - target, axis=1)

        cost = {int(i): math.dist(start, self.corners[i]) for i in np.flatnonzero(from_start)}
        parent: dict[int, Any] = dict.fromkeys(cost)
        queue = [(c + left[i], i) for i, c in cost.items()]
        heapq.heapify(queue)
        done = set()
        end = len(self.corners)  # stands for the goal
        while queue:
            _, node = heapq.heappop(queue)
            if node == end:
                turns = []
                step = parent[end]
                while step is not None:
                    turns.append((float(self.corners[step][0]), float(self.corners[step][1])))
                    step = parent[step]
                return turns[::-1] + [goal]
            if node in done:
                continue
            done.add(node)
            if to_goal[node]:
                total = cost[node] + left[node]
                if total < cost.get(end, math.inf):
                    cost[end], parent[end] = total, node
                    heapq.heappush(queue, (total, end))
            for other in map(int, np.flatnonzero(self._visible[node])):
                total = cost[node] + math.dist(self.corners[node], self.corners[other])
                if total < cost.get(other, math.inf):
                    cost[other], parent[other] = total, node
                    heapq.heappush(queue, (total + left[other], other))
        return None


def cast_rays(
    boxes: Boxes, origin: np.ndarray[Any, Any], directions: np.ndarray[Any, Any], max_range: float
) -> np.ndarray[Any, Any]:
    """Distance along each unit direction (n, 3) to a box or the ground (z=0).

    ``max_range`` where nothing is hit.
    """
    best = np.full(len(directions), float(max_range))
    with np.errstate(divide="ignore", invalid="ignore"):
        inverse = 1.0 / directions
        if origin[2] > 0:
            ground = -origin[2] * inverse[:, 2]
            best = np.where(directions[:, 2] < 0, np.minimum(best, ground), best)
        for lo, hi in zip(*boxes):
            a, b = (lo - origin) * inverse, (hi - origin) * inverse
            near = np.fmin(a, b).max(axis=1)
            far = np.fmax(a, b).min(axis=1)
            hit = (near <= far) & (near > 0)
            best = np.where(hit, np.minimum(best, near), best)
    return best


#: `View.surface` where there is no box: nothing at all, or the ground.
NOTHING, GROUND = -2, -1

#: Direction to the sun, for shading (unit vector).
_SUN = np.array([0.4, 0.25, 0.88]) / np.linalg.norm([0.4, 0.25, 0.88])


@dataclass(frozen=True)
class View:
    """What a camera sees, one value per pixel (height, width)."""

    depth: np.ndarray[Any, Any]  #: metres along the optical axis
    surface: np.ndarray[Any, Any]  #: index of the box, or NOTHING or GROUND
    light: np.ndarray[Any, Any]  #: how squarely the surface faces the sun, 0 to 1


def camera_view(
    boxes: Boxes,
    origin: np.ndarray[Any, Any],
    heading: float,
    width: int,
    height: int,
    max_range: float,
    fov: float = 90.0,
    fov_vertical: Optional[float] = None,
) -> View:
    """See the boxes and the ground with a level camera.

    `fov` is the horizontal field of view in degrees, below 180. Without a
    vertical one, pixels are square.

    Boxes are upright, so each image column meets a box over one depth
    interval, and so does each row; a pixel's depth is where both have begun.
    """
    for angle in (fov, fov_vertical):
        if angle is not None and not 0 < angle < 180:
            raise ValueError(f"a camera's field of view is between 0 and 180 degrees, not {angle}")
    wide = math.tan(math.radians(fov) / 2)  # tangent of the view angle at the edge
    tall = wide * height / width
    if fov_vertical is not None:
        tall = math.tan(math.radians(fov_vertical) / 2)
    offsets = (np.arange(width) + 0.5 - width / 2) / (width / 2) * wide
    forward = np.array([math.cos(heading), math.sin(heading)])
    right = np.array([forward[1], -forward[0]])
    columns = forward + offsets[:, None] * right  # (width, 2)
    up = -(np.arange(height) + 0.5 - height / 2) / (height / 2) * tall

    depth = np.full((height, width), max_range, dtype=np.float32)
    surface = np.full((height, width), NOTHING, dtype=np.int32)
    light = np.ones((height, width), dtype=np.float32)
    with np.errstate(divide="ignore", invalid="ignore"):
        if origin[2] > 0:
            ground = np.where(up < 0, -origin[2] / up, np.inf)
            rows = np.flatnonzero(ground < max_range)
            depth[rows] = ground[rows, None]
            surface[rows] = GROUND
            light[rows] = _SUN[2]
        for index, (lo, hi) in enumerate(zip(*boxes)):
            a, b = (lo[:2] - origin[:2]) / columns, (hi[:2] - origin[:2]) / columns
            enter = np.fmin(a, b)
            near, far = enter.max(axis=1), np.fmax(a, b).min(axis=1)
            seen = np.flatnonzero((near < far) & (far > 0) & (near < max_range))
            if not len(seen):
                continue
            c, d = (lo[2] - origin[2]) / up, (hi[2] - origin[2]) / up
            low, high = np.fmin(c, d), np.fmax(c, d)
            rows = np.flatnonzero((high > 0) & (low < max_range))
            if not len(rows):
                continue
            r0, r1, c0, c1 = rows[0], rows[-1] + 1, seen[0], seen[-1] + 1
            level, side = low[r0:r1, None], near[None, c0:c1]
            start = np.maximum(level, side)
            stop = np.minimum(high[r0:r1, None], far[None, c0:c1])
            hit = (start < stop) & (start > 0) & (start < depth[r0:r1, c0:c1])
            depth[r0:r1, c0:c1][hit] = start[hit]
            surface[r0:r1, c0:c1][hit] = index
            # A side faces against the ray; from above one sees the top.
            axis = enter[c0:c1].argmax(axis=1)
            facing = -np.sign(columns[c0:c1][np.arange(c1 - c0), axis]) * _SUN[axis]
            flat = np.where(up[r0:r1] < 0, _SUN[2], -_SUN[2])
            shine = np.where(level > side, flat[:, None], facing[None])
            light[r0:r1, c0:c1][hit] = np.maximum(shine, 0.0)[hit]
    return View(depth, surface, light)


def depth_image(
    boxes: Boxes, origin: np.ndarray[Any, Any], heading: float, size: int, max_range: float
) -> np.ndarray[Any, Any]:
    """Depth along the optical axis for a level, square, 90-degree camera."""
    return camera_view(boxes, origin, heading, size, size, max_range).depth
