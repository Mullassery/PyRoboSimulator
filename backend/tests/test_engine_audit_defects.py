"""Regression tests for the point-engine and pathfinding audit defects."""

import base64
import io
import math

import numpy as np
import pytest
from PIL import Image

from services.pathfinding import AStarPathfinder, NavigationMesh, RVOAvoidance, Vector2
from services.simulation_engine import SENSOR_HEIGHT, SimulationEngine, Vector3
from src.services.scene_geometry import boxes_from_obstacles, containing_box, grow


def one_agent(position, goal=None, obstacles=(), timestep=0.05):
    engine = SimulationEngine(
        num_agents=1,
        duration=1000,
        timestep=timestep,
        num_obstacles=0,
        world_bounds=(0, 200, 0, 200),
    )  # fmt: skip
    engine.obstacles = [
        {
            "id": i,
            "type": "wall",
            "position": {"x": x, "y": y, "z": 0},
            "size": {"x": w, "y": h, "z": 5},
        }
        for i, (x, y, w, h) in enumerate(obstacles)
    ]
    agent = engine.agents[0]
    agent.position = Vector3(*position, 0)
    agent.goal = Vector3(*goal, 0) if goal else None
    return engine, agent


# ---------------- D12: walls ----------------


@pytest.mark.parametrize("seed", [1, 42])
@pytest.mark.parametrize("timestep", [0.016, 0.5])
def test_no_agent_is_ever_inside_an_obstacle(seed, timestep):
    engine = SimulationEngine(60, 60, timestep=timestep, num_obstacles=30, seed=seed)
    walls = grow(boxes_from_obstacles(engine.obstacles), 0.5)
    for _ in range(600):
        engine.step()
        for agent in engine.agents.values():
            assert containing_box(walls, agent.position.x, agent.position.y) is None


def test_agent_goes_around_a_wall_to_its_goal():
    engine, agent = one_agent((50, 100), (150, 100), [(100, 100, 20, 80)])
    for _ in range(2000):
        engine.step()
        if agent.reached_goal:
            break
    assert agent.reached_goal
    assert engine.total_collisions == 0
    assert max(abs(y - 100) for _, y in agent.trajectory) > 40


def test_hitting_a_wall_stops_the_agent_and_is_reported_once():
    engine, agent = one_agent((50, 100), None, [(100, 100, 20, 80)], timestep=5.0)
    agent.velocity = Vector3(9, 1, 0)  # 45 m a step: far enough to jump over
    engine.step()
    engine.step()
    assert agent.position.x == pytest.approx(89.5)  # wall at 90, radius 0.5
    assert agent.velocity.x == 0 and agent.velocity.y == 1
    hits = [e for e in engine.events if e.event_type == "collision"]
    assert [(e.agent_ids, e.data["obstacle_id"]) for e in hits] == [([0], 0)]


def test_world_without_free_space_is_refused():
    with pytest.raises(ValueError, match="room"):
        SimulationEngine(5, 1, num_obstacles=300, world_bounds=(0, 30, 0, 30))


def _depth(agent):
    raw = agent._apply_depth_sensor_effects
    agent._apply_depth_sensor_effects = lambda image, **_: image  # noise off
    image = np.frombuffer(base64.b64decode(agent.generate_depth_map()), dtype=np.float32)
    agent._apply_depth_sensor_effects = raw
    return image.reshape(512, 512)


@pytest.mark.parametrize("heading", [0, 90, 180, 270])
def test_depth_camera_sees_the_wall_it_faces(heading):
    direction = (round(math.cos(math.radians(heading))), round(math.sin(math.radians(heading))))
    wall = (100 + 30 * direction[0], 100 + 30 * direction[1], 20, 20)
    engine, agent = one_agent((100, 100), None, [wall])
    agent.velocity = Vector3(direction[0], direction[1], 0)
    image = _depth(agent)
    assert image[250, 256] == pytest.approx(20, abs=1e-3)  # flat face: same depth all over it
    assert image[250, 200] == pytest.approx(20, abs=1e-3)
    assert image[0, 256] == 300  # sky
    # Straight down 45 degrees, the ground is as far ahead as the camera is high.
    assert image[511, 256] == pytest.approx(SENSOR_HEIGHT, rel=0.01)


def test_lidar_measures_walls_ground_and_other_agents():
    engine = SimulationEngine(2, 1, num_obstacles=0, world_bounds=(0, 200, 0, 200))
    engine.obstacles = [
        {
            "id": 0,
            "type": "wall",
            "position": {"x": 130, "y": 100, "z": 0},
            "size": {"x": 20, "y": 20, "z": 5},
        }
    ]
    engine.agents[0].position = Vector3(100, 100, 0)
    engine.agents[1].position = Vector3(100, 110, 0)
    cloud = np.array(
        engine.agents[0].generate_lidar_cloud(
            beam_spread=0, multipath_probability=0, add_temporal_jitter=False
        )
    )
    cloud = cloud.reshape(16, 512, 3)
    level = 8  # the layer at zero elevation
    assert cloud[level, 0] == pytest.approx([20, 0, 0], abs=1e-6)  # wall ahead
    assert np.linalg.norm(cloud[level, 256]) == pytest.approx(300)  # nothing behind
    down = cloud[0, 256]  # 15 degrees down, away from everything
    assert down[2] == pytest.approx(-SENSOR_HEIGHT)
    beside = cloud[6, 128]  # slightly down, toward the other agent
    assert beside[1] == pytest.approx(9.5, abs=1e-6)


# ---------------- D13: path planning ----------------


def grid(columns, rows, blocked=(), size=1.0):
    mesh = NavigationMesh(grid_size=size)
    for x in range(columns):
        for y in range(rows):
            corners = [(x, y), (x + 1, y), (x + 1, y + 1), (x, y + 1)]
            mesh.add_polygon(
                [Vector2(a * size, b * size) for a, b in corners], walkable=(x, y) not in blocked
            )
    return mesh


@pytest.mark.parametrize("size", [0.25, 1.0, 10.0])
def test_path_never_enters_a_blocked_cell(size):
    blocked = {(2, y) for y in range(4)}
    mesh = grid(5, 5, blocked, size)
    path = AStarPathfinder(mesh).find_path(
        Vector2(0.5 * size, 0.5 * size), Vector2(4.5 * size, 0.5 * size)
    )
    assert path is not None
    for a, b in zip(path, path[1:]):
        for s in np.linspace(0, 1, 101):
            x, y = (a.x + s * (b.x - a.x)) / size, (a.y + s * (b.y - a.y)) / size
            assert not any(
                cx + 1e-6 < x < cx + 1 - 1e-6 and cy + 1e-6 < y < cy + 1 - 1e-6
                for cx, cy in blocked
            )


def test_closed_wall_has_no_path():
    mesh = grid(5, 5, {(2, y) for y in range(5)})
    assert AStarPathfinder(mesh).find_path(Vector2(0.5, 0.5), Vector2(4.5, 0.5)) is None


def test_cells_touching_at_a_corner_are_not_connected():
    mesh = grid(2, 2, {(0, 1), (1, 0)})
    assert AStarPathfinder(mesh).find_path(Vector2(0.5, 0.5), Vector2(1.5, 1.5)) is None


def test_new_obstacle_voids_cached_paths():
    mesh = grid(3, 1)
    finder = AStarPathfinder(mesh)
    ends = Vector2(0.5, 0.5), Vector2(2.5, 0.5)
    assert finder.find_path(*ends) is not None
    mesh.add_obstacle(Vector2(1.9, 0.5), 0.05)  # inside the middle cell, off its centre
    assert finder.find_path(*ends) is None


# ---------------- D14: avoidance ----------------


def test_overlapping_agents_move_apart():
    v = RVOAvoidance(agent_radius=0.5).compute_avoidance_velocity(
        Vector2(0, 0), Vector2(1, 0), Vector2(10, 0), [(Vector2(0.5, 0), Vector2(0, 0))]
    )
    assert v.x == pytest.approx(-10) and v.y == pytest.approx(0)


def _drive(starts, goals, moving, steps=400, dt=0.05, speed=2.0):
    """Let agents avoid each other; returns the closest approach and end points."""
    rvo = RVOAvoidance(agent_radius=0.5, time_horizon=3.0)
    pos = [Vector2(*p) for p in starts]
    vel = [Vector2(0, 0) for _ in starts]
    closest = math.inf
    for _ in range(steps):
        chosen = []
        for i, p in enumerate(pos):
            if not moving[i] or p.distance_to(Vector2(*goals[i])) < 0.2:
                chosen.append(Vector2(0, 0))
                continue
            near = [(pos[j], vel[j]) for j in range(len(pos)) if j != i]
            chosen.append(
                rvo.compute_avoidance_velocity(p, vel[i], Vector2(*goals[i]), near, speed)
            )
        vel = chosen
        pos = [Vector2(p.x + v.x * dt, p.y + v.y * dt) for p, v in zip(pos, vel)]
        for i in range(len(pos)):
            for j in range(i):
                closest = min(closest, pos[i].distance_to(pos[j]))
    return closest, pos


@pytest.mark.parametrize(
    "starts, goals, moving",
    [
        ([(0, 0), (10, 0)], [(10, 0), (0, 0)], [True, True]),  # head-on
        ([(0, 0), (5, 0)], [(10, 0), (5, 0)], [True, False]),  # someone standing in the way
        ([(0, 0), (5, -5)], [(10, 0), (5, 5)], [True, True]),  # crossing
    ],
)
def test_agents_pass_without_touching_and_arrive(starts, goals, moving):
    closest, ends = _drive(starts, goals, moving)
    assert closest >= 1.0 - 0.02  # two radii
    for end, goal, moves in zip(ends, goals, moving):
        if moves:
            assert end.distance_to(Vector2(*goal)) < 0.3


# ---------------- the RGB and thermal cameras look at the world ----------------


def _rgb(agent, **kw):
    kw.setdefault("color_grading", "none")
    raw = base64.b64decode(agent.generate_rgb_frame(**kw))
    return np.asarray(Image.open(io.BytesIO(raw))).astype(int)


def _thermal(agent, **kw):
    kw.setdefault("calibration_error", 0.0)
    raw = base64.b64decode(agent.generate_thermal_image(**kw))
    return np.frombuffer(raw, dtype=np.float32).reshape(256, 256)


def _is_brick(pixels):
    return pixels[..., 0] - pixels[..., 2] > 25


@pytest.mark.parametrize("heading", [0, 90, 180, 270])
def test_camera_sees_the_wall_it_faces_and_not_the_one_behind(heading):
    turn = math.radians(heading)
    ahead = (100 + 20 * math.cos(turn), 100 + 20 * math.sin(turn))
    _, agent = one_agent((100, 100), obstacles=[(*ahead, 10, 10)])
    agent._heading = turn
    # 15 m away, 10 m wide, up to 2.5 m high; the camera is at 1 m.
    wall = _is_brick(_rgb(agent))
    rows, cols = np.nonzero(wall)
    f = 320
    assert np.percentile(cols, [1, 99]) == pytest.approx([320 - f / 3, 320 + f / 3], abs=5)
    assert np.percentile(rows, [1, 99]) == pytest.approx([240 - f * 0.1, 240 + f / 15], abs=4)
    agent._heading = turn + math.pi
    assert not _is_brick(_rgb(agent)).any()


def test_camera_picture_agrees_with_the_depth_camera():
    engine = SimulationEngine(12, 10, num_obstacles=8, seed=4, world_bounds=(0, 300, 0, 300))
    for agent in engine.agents.values():
        view, surfaces = agent._look(512, 512)
        assert np.array_equal(np.minimum(view.depth, 300), _depth(agent))
        assert len(surfaces) == 2 + 8 + 11


def test_obstacle_on_the_left_is_on_the_left():
    _, agent = one_agent((100, 100), obstacles=[(120, 112, 10, 10)])  # +y is left of +x
    wall = _is_brick(_rgb(agent))
    assert wall[:, :320].sum() > 1000 and wall[:, 330:].sum() == 0


@pytest.mark.parametrize(
    "state, channel", [("moving", 1), ("collision", 0), ("idle", 2)]
)  # fmt: skip
def test_other_agents_are_seen_in_the_colour_of_their_state(state, channel):
    engine = SimulationEngine(2, 10, num_obstacles=0, world_bounds=(0, 200, 0, 200))
    viewer, other = engine.agents.values()
    viewer.position, viewer.velocity = Vector3(100, 100, 0), Vector3(0, 0, 0)
    other.position, other.state = Vector3(105, 100, 0), state
    patch = _rgb(viewer)[270:280, 310:330].mean(axis=(0, 1))
    assert patch.argmax() == channel
    assert patch[channel] > 80


def test_near_wall_hides_the_one_behind_and_sides_are_shaded():
    _, agent = one_agent((100, 100), obstacles=[(160, 100, 10, 40), (120, 100, 10, 10)])
    view, _ = agent._look(640, 480)
    assert view.surface[240, 320] == 1  # the near one
    assert view.surface[240, 432] == 0  # past its edge
    # From the north-east one sees two sides, which face the sun differently.
    _, agent = one_agent((143, 140), obstacles=[(120, 120, 10, 10)])
    agent._heading = -3 * math.pi / 4
    view, _ = agent._look(640, 480)
    assert len(np.unique(view.light[view.surface == 0])) == 2


@pytest.mark.parametrize("heading", [0.0, math.pi / 2])
def test_motion_blur_is_what_the_camera_passes_while_exposed(heading):
    turn = np.array([math.cos(heading), math.sin(heading)])
    _, agent = one_agent((100, 100), obstacles=[(*(100 + 20 * turn), 10, 10)])
    agent.velocity = Vector3(*(10 * turn), 0)
    sharp = agent.picture(640, 480)
    blurred = agent.picture(640, 480, exposure=0.2)  # 2 m closer at the end
    changed = np.flatnonzero(np.abs(blurred - sharp)[230].max(axis=1) > 1)
    # The wall's edge moves from 5/15 to 5/13 of half the picture.
    assert changed.max() == pytest.approx(320 + 320 * 5 / 13, abs=1.5)
    assert changed[changed > 320].min() == pytest.approx(320 + 320 * 5 / 15, abs=1.5)
    assert np.array_equal(blurred[230, 320], sharp[230, 320])  # straight ahead stays sharp
    steps = np.abs(np.diff(blurred[230, 420:450, 0]))
    assert steps.max() < np.abs(np.diff(sharp[230, 420:450, 0])).max() / 3
    agent.velocity = Vector3(0, 0, 0)
    agent._heading = heading
    assert np.array_equal(agent.picture(640, 480, exposure=0.2), sharp)


def test_thermal_camera_reads_the_temperature_of_what_it_sees():
    engine = SimulationEngine(2, 10, num_obstacles=0, world_bounds=(0, 200, 0, 200))
    engine.obstacles = [
        {"id": 0, "type": "wall", "position": {"x": 120, "y": 115, "z": 0},
         "size": {"x": 10, "y": 10, "z": 5}}
    ]  # fmt: skip
    viewer, other = engine.agents.values()
    viewer.position, viewer.velocity = Vector3(100, 100, 0), Vector3(0, 0, 0)
    other.position = Vector3(105, 100, 0)
    image = _thermal(viewer)
    view, _ = viewer._look(256, 256)
    vehicle, wall = view.surface == 1, view.surface == 0
    assert vehicle.sum() > 200 and wall.sum() > 200
    # Painted metal at 30 C (emissivity 0.85), a wall at 22 C (0.90), the rest at 20 C.
    assert image[vehicle].mean() == pytest.approx(28.5, abs=0.2)
    assert image[wall].mean() == pytest.approx(21.8, abs=0.1)
    assert image[view.surface < 0].mean() == pytest.approx(20.0, abs=0.05)


def test_thermal_calibration_error_is_a_fixed_offset_of_the_camera():
    engine = SimulationEngine(200, 10, num_obstacles=0, seed=3)
    offsets = []
    for agent in engine.agents.values():
        first = _thermal(agent, calibration_error=2.0)
        offsets.append(first[:100].mean() - 20.0)  # the sky
    again = _thermal(agent, calibration_error=2.0)[:100].mean() - 20.0
    assert again == pytest.approx(offsets[-1], abs=0.02)
    assert np.std(offsets) == pytest.approx(2.0, rel=0.2)
