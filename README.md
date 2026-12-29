# PyRoboSimulator

**Simulate the fleet. Generate the scenario. Inspect the sensor stream.** An AI-native multi-agent simulator with a pip-installable Rust core, a FastAPI simulation service, synthetic RGB/depth/LiDAR/thermal sensors, and real MuJoCo physics.

<!-- badges:start -->
[![PyPI Version](https://img.shields.io/pypi/v/pyrobosimulator?logo=pypi&logoColor=white)](https://pypi.org/project/pyrobosimulator/)
[![PyPI Downloads](https://img.shields.io/pypi/dm/pyrobosimulator?label=downloads%2Fmonth&logo=pypi&logoColor=white)](https://pypistats.org/packages/pyrobosimulator)
[![Python Versions](https://img.shields.io/pypi/pyversions/pyrobosimulator?logo=python&logoColor=white)](https://pypi.org/project/pyrobosimulator/)
[![License](https://img.shields.io/github/license/Mullassery/PyRoboSimulator)](https://github.com/Mullassery/PyRoboSimulator/blob/main/LICENSE)

[![CI](https://github.com/Mullassery/PyRoboSimulator/actions/workflows/ci-cd.yaml/badge.svg?branch=main)](https://github.com/Mullassery/PyRoboSimulator/actions/workflows/ci-cd.yaml)
[![NVIDIA](https://img.shields.io/badge/NVIDIA-optional-76B900?logo=nvidia&logoColor=white)](#nvidia-ecosystem)

[![GitHub Stars](https://img.shields.io/github/stars/Mullassery/PyRoboSimulator?style=social)](https://github.com/Mullassery/PyRoboSimulator/stargazers)
[![GitHub Forks](https://img.shields.io/github/forks/Mullassery/PyRoboSimulator?style=social)](https://github.com/Mullassery/PyRoboSimulator/forks)
[![Last Commit](https://img.shields.io/github/last-commit/Mullassery/PyRoboSimulator)](https://github.com/Mullassery/PyRoboSimulator/commits/main)
[![Open Issues](https://img.shields.io/github/issues/Mullassery/PyRoboSimulator)](https://github.com/Mullassery/PyRoboSimulator/issues)
<!-- badges:end -->

> **Why it exists:** testing multi-robot behavior needs thousands of cheap, reproducible runs — not one expensive photo-real scene. PyRoboSimulator gives you a fast multi-agent core, a service API for parallel experiments, and pluggable physics: real MuJoCo today, NVIDIA Isaac Sim as an explicit scaffold, not a fake integration.

## Two pieces, one name

| Piece | Install | What you get |
|---|---|---|
| **Rust core** | `pip install pyrobosimulator` | `World`, `Agent`, `AgentType`, `Mission`, `NarrativeEngine`, `ROS2Bridge`, `StorageEngine`; gravity, forward-Euler integration, pairwise collision detection, RocksDB event log. |
| **FastAPI service** | run from `backend/` | `SimulationEngine`, scenario generation, synthetic sensors, REST/SSE API, MuJoCo/Gazebo/Isaac Sim backend interfaces. |

`SimulationEngine` and `ScenarioBuilder` are **not** in the pip package. They live in `backend/`; install that from source.

## 60-second quickstart

```bash
pip install pyrobosimulator
```

```python
from pyrobosimulator import World, Agent, AgentType

world = World("demo")
robot = Agent("robot-1", AgentType.Robot)
robot.set_position(0.0, 0.0, 10.0)
robot.set_mass(1.0)
world.add_agent(robot)

for _ in range(100):          # 1 simulated second at 10 ms
    world.step(0.01)

print(world.get_agent(robot.id()).position())
print("collisions:", world.detect_collisions())
```

Backend service (from source):

```bash
git clone ../PyRoboSimulator
cd PyRoboSimulator/backend
pip install -e ".[dev]"
uvicorn src.main:app --reload
```

```bash
API=http://localhost:8000/api/v1
curl -X POST $API/auth/register -H "Content-Type: application/json" \
  -d '{"email": "me@example.com", "password": "a-long-password"}'
curl -X POST $API/auth/login -H "Content-Type: application/json" \
  -d '{"email": "me@example.com", "password": "a-long-password"}'   # -> access_token
curl -X POST $API/simulations -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "first", "num_agents": 50, "duration": 30.0, "seed": 7}'
curl -X POST $API/simulations/1/start -H "Authorization: Bearer $TOKEN"
curl $API/simulations/1/summary -H "Authorization: Bearer $TOKEN"
```

## NVIDIA ecosystem

PyRoboSimulator is **NVIDIA-optional today**. The core, tests, and the working MuJoCo backend need no NVIDIA GPU or driver. The NVIDIA seams are deliberately labeled so nobody mistakes a scaffold for an integration.

| Component | Status | What it actually does |
|---|---|---|
| Isaac Sim physics backend | **Real adapter, hardware-unverified** | `backend/src/simulators/isaac_sim_backend.py` uses `backend/src/integrations/isaac_sim_runtime.py` with lazy imports/version fallbacks; `initialize()` fails fast with `EnvironmentError` if Omniverse/Isaac Sim + NVIDIA GPU absent. Requires Omniverse + NVIDIA GPU. |
| Gazebo physics backend | **Scaffold only** | Same fail-fast pattern. Not a working integration. Reading robot, sensor or contact data raises `NotImplementedError`, as it does for Isaac Sim. |
| MuJoCo physics backend | **Working** | Loads real MJCF/URDF models, steps real dynamics, extracts body/joint/contact/sensor state. CPU by default. |
| SANA-WM scenario / video provider | **Real adapter, hardware-unverified** | `backend/src/integrations/sana_wm.py` discovers NVlabs/Sana, builds the upstream CLI, runs without shell, writes provenance manifest (hashes/git/model/sha256/synthetic). Requires Python 3.11+, CUDA 12.8/cu128, H100/GB200, weights; not verified here. |
| NVIDIA GPU requirement | **None** | `pip install pyrobosimulator`, the backend, tests, and MuJoCo run CPU-first. |

**The honest headline:** this repo is NVIDIA-optional, not NVIDIA-powered. The Isaac Sim and SANA-WM adapters are written against the real tools but have never been run on the hardware they need. The simulator earns its keep today with a real Rust core, a real MuJoCo path, and a service API you can run on a laptop.

## At a glance

| Area | Status |
|---|---|
| Rust core physics (`World.step`, gravity, collision) | **Beta**, unit-tested |
| RocksDB event log (`StorageEngine`) | **Beta** |
| FastAPI simulation service + REST/SSE | **Beta**: a started simulation runs `SimulationEngine`; kept in memory, one process |
| Browser viewer (`frontend/`) | **Beta**: log in and watch your own simulation live |
| MuJoCo physics backend | **Beta** (optional `[physics]`) |
| Procedural scenarios (parking lot, warehouse, urban street) | **Beta** |
| RGB / depth / LiDAR / thermal without MuJoCo | **Beta**: all look at the obstacles, agents and ground of the world, drawn as plain boxes |
| Deterministic domain randomization | **Beta** for seeded draws; bit-exact cross-machine MuJoCo not verified |
| Gymnasium / PettingZoo adapters | **Beta** (`[rl]`) |
| Isaac Sim backend | **Alpha**: an adapter, never run on real hardware; fails fast without it |
| Gazebo backend | **Stub**, fails fast |
| SANA-WM synthetic video | **Alpha**: an adapter, never run on real hardware |
| Published 100K-agent / performance claims | **Unverified** |
| Backend test suite | **Green** in CI, with a type-error backlog that may only shrink |
| "Production-grade" / certified | **No** — beta |

## What it is

PyRoboSimulator is two separately-installed pieces under one name:

1. **A pip-installable Rust core** (`pip install pyrobosimulator`) exposing `World`, `Agent`, `AgentType`, `Mission`, `NarrativeEngine`, `ROS2Bridge`, and `StorageEngine`. It provides real multi-agent state, gravity, forward-Euler integration, and pairwise collision detection, plus a RocksDB-backed event log.
2. **A FastAPI backend service** run from source in `backend/`. It provides the simulation loop (`SimulationEngine`), procedural world generation (`ScenarioBuilder`), synthetic RGB/Depth/Lidar/Thermal sensors, a REST API, and the pluggable physics backends (MuJoCo, Gazebo, Isaac Sim).

The two are not interchangeable — read **What it is not** before copying any example.

```mermaid
flowchart LR
    Client[REST / SSE client, browser viewer] --> API[FastAPI service]
    API -->|simulations| Engine[SimulationEngine: points in 2D]
    API -->|sessions| Runner[ScenarioRunner]
    Runner --> Physics{Physics backend}
    Physics -->|working| MuJoCo[MuJoCo]
    Physics -->|stub| Gazebo[Gazebo]
    Physics -->|unverified adapter| Isaac[Isaac Sim]
    Engine --> Sensors[Camera, depth, LiDAR and thermal of the boxes in the world]
    Engine --> Store[(In-memory stores)]
    Core[Rust core: World / Agent / Storage] -.separate pip install.-> Client
```

## Simulated, and really computed

These are computed from the world. Only `MockBackend` makes up sensor data; it is for
testing code without a simulator.

- Positions, velocities, collisions and goals (`SimulationEngine`, Rust core), and what `SimulationEngine` cameras, depth, LiDAR and thermal see of the obstacles, agents and ground
- The same with a resolution, field of view and range of your choice, without noise: `SensorManager(engine.agents[0])` in `services/sensors.py`
- MuJoCo dynamics, contacts, ground truth, and its camera, depth, LiDAR, IMU, GPS and thermal readings, each from the link the sensor is mounted on
- Noise, distortion, rain and multipath applied to a reading you supply (`sensors/noise_models.py`)

**Same seed, same result.** `SimulationEngine(seed=...)` decides the world and every
agent's sensor noise, `reset(seed=...)` starts it over, and neither touches NumPy's
global random state. `ScenarioBuilder.random_world`, `AdvancedScenarioGenerator`,
`StoryBranchingEngine` and the noise models take a `seed` or `rng`; without one they
differ every time. Scenario manifests carry their own seed.

## Features

- **Multi-agent physics (pip core)** — `World.step(dt)` applies gravity to every agent and integrates; `Agent.apply_force()`, velocity clamping, `World.detect_collisions()` (O(n²) pairwise).
- **RocksDB event log (pip core)** — `StorageEngine` is a real on-disk append-only store keyed by `world_id`.
- **Simulation loop (backend)** — configurable timestep (default 16 ms @ 60 Hz), sphere collision between every pair of agents, boundary conditions, seeded worlds and `reset()`.
- **Synthetic sensors (backend)** — RGB camera, depth, Lidar point clouds, and thermal cameras with per-agent configuration. All four see the same obstacles and agents, as plain boxes without textures or shadows. Temperatures are fixed per kind of thing (vehicle 30 °C, obstacle 22 °C, ground and sky 20 °C).
- **Real MuJoCo backend** — loads real MJCF/URDF models, steps real dynamics, and extracts body/joint/contact/sensor state.
- **Deterministic visual/domain randomization** — lighting, friction, and mass draws use one generator seeded from `SimulatorConfig.seed` (or a per-world `WorldConfig.seed`); mock camera/Lidar/raycast data follows the same seeded pattern.
- **World generation** — built-in parking-lot, warehouse, and urban-street scenarios; procedural obstacle placement; reproducible seeds.
- **REST API** — simulation CRUD, status, results, and SSE streaming; JWT auth with bcrypt; OpenAPI docs at `/docs`.
- **Agent behavior (backend)** — behavior trees, A*/NavMesh pathfinding with RVO avoidance, multi-layer agent memory, and multi-agent messaging.
- **Narrative + learning (backend)** — Claude-backed NLP→scenario conversion, curriculum learning, and fleet learning.

## Who it's for / Use cases

- **Autonomous-vehicle algorithm testing** — scripted urban scenarios with many agents to exercise collision avoidance.
- **Multi-robot coordination** — warehouse fleets, formation control, and communication testing.
- **Sensor-fusion research** — synchronized synthetic RGB/depth/Lidar/thermal streams per agent.
- **RL / imitation-learning experiments** — procedural environments with deterministic seeds.
- **Service integration** — drive simulations over the REST API instead of embedding the engine.
- **MuJoCo users** — bring real MJCF/URDF models and step real dynamics through the backend.

## What it is not

- **`pip install pyrobosimulator` does not include `SimulationEngine` or `ScenarioBuilder`.** Those live only in the `backend/` service; install from source to use them.
- **Some parts need something from you.** Missions need your action handlers and a plan parser, the regional learner (`src/ari`) your data sources, and dataset export your labels or models. Without them they raise an error; they do not make up a result.
- **`NarrativeEngine.generate_from_events` is not implemented in the Rust core** — it raises `NotImplementedError` by design. Use the Claude-backed path in `backend/src/narratives/narrative_converter.py`.
- **Gazebo backend is not a real integration.** `initialize()` raises `EnvironmentError`. Isaac Sim has a real adapter/runtime with lazy imports and fallbacks, but requires Omniverse + NVIDIA GPU and fails fast if unavailable; only MuJoCo is a working physics backend in typical dev/CI.
- **SANA-WM integration is a real adapter (hardware-unverified).** `backend/src/integrations/sana_wm.py` can invoke the upstream CLI, record provenance, and label outputs as synthetic; inference requires Python 3.11+, CUDA 12.8, H100/GB200, and weights not present here.
- **Simulations and users are kept in memory.** They are gone after a restart, and several worker processes would each have their own. The PostgreSQL/Redis integration is partially wired, not fully load-bearing.
- **The published performance benchmarks are not backed by a committed, reproducible benchmark suite** — treat them as unverified historical claims. The `100K+ agents` figure is not reproduced here.
- **Not a certified or production-verified simulator.** Development status is Beta.
- **Physics determinism is only partially verified.** Seeded RNG makes domain-randomization values and visual metadata reproducible, but bit-exact MuJoCo trajectories across different OSes, CPUs, or MuJoCo versions are not verified.
- **The REST service is not for large runs.** Every pair of agents is compared in every step, so a start that would take more than ten minutes or so is refused (about 1,200 agents for a simulated minute).
- **In the Gymnasium adapter the action is the goal**, and the reward compares the distance to the old goal with the distance to the new one. An agent that asks to be where it already is gets rewarded; shape your own reward before training on it.

## Project status

**Beta** (Development Status 4), source version **0.15.0**. The Rust core (`World`/`Agent`/`StorageEngine`, real gravity, integration, collision detection, RocksDB storage) and the MuJoCo backend are implemented and unit-tested; The REST service is beta too, and keeps everything in memory. Still alpha: the Isaac Sim and SANA-WM adapters, never run on real hardware. Gazebo is a stub that fails fast. CI runs the backend suite (1,000+ tests), the Rust core, the Python package and the frontend (lint, types, tests, build). Strict `mypy` still lists 385 errors in the backend; CI fails on any new one. See [docs/internal/ROADMAP_HONEST.md](docs/internal/ROADMAP_HONEST.md).

## What is tested

**Well**: automated tests run the real code, including failures, against the real database or service it needs. **Partly**: only some paths are tested, or a local stand-in replaces the outside service. **No**: no automated test runs it. Try anything not marked **Well** with your own setup before you rely on it.

| Area | Tested | How | Not tested |
|---|---|---|---|
| Rust core: world, gravity, collisions, event log | **Well** | 22 Rust tests, and the built package in Python | No known gap |
| MuJoCo physics and its sensors | **Well** | Real MuJoCo, including the same result for the same seed | The same result on different processors or MuJoCo versions |
| Scenarios, recordings, sessions | **Well** | Real runs from manifests, and recordings read back | No known gap |
| REST API: sign-in, simulations, results | **Well** | Real runs through the API, including who may see what | Restarts and several processes: everything is kept in memory |
| Gymnasium and PettingZoo adapters | **Partly** | Short runs, alone and with the engine | Gymnasium's own checker; training an agent; the reward can be cheated |
| Camera, depth, LiDAR and thermal without MuJoCo | **Partly** | Position, size and temperature of known obstacles and agents in the pictures; distances; repeatability | Comparison with real cameras: everything is a plain box |
| Replaying real recordings (`realtoism`) | **Partly** | Unit tests with small ROS 1 and ROS 2 recordings written by the tests | Recordings from a real robot |
| Narratives | **Partly** | Unit tests; a third to two thirds of the code is run | Turning longer stories into scenarios |
| Browser viewer | **Partly** | 95 unit tests, types and build; the live stream and its controls against the real service | Automated tests in a browser |
| PostgreSQL and Redis | **Partly** | Database models, and the cache with a stand-in | A running server with either |
| Isaac Sim, SANA-WM | **No** | Only that they refuse clearly when the hardware is missing | Any run on the hardware they need |
| Gazebo | **No** | Only that it refuses clearly | It is a stub |
| Missions, dataset export, regional learner | **Partly** | Unit tests with stand-in handlers, labels and sources | A real robot, model or data source |
| World generation and narratives with Claude | **Partly** | The requests, and how answers are read, with a stand-in for Claude | A call to the real service |
| Command line, examples, optional extras | **Well** | Run as a user would, including with packages missing | No known gap |
| Docker images | **Partly** | Built and run by hand on arm64, with a camera session and a live viewer | Automated tests; Kubernetes |
| Speed and 100,000 agents | **No** | No test | There is no benchmark |

Last checked: 2026-12-28.

## Installation

```bash
pip install pyrobosimulator
```

This installs only the Rust core (Python 3.11+). `pyrobosimulator dashboard` shows what
your installation can do. Extras: `[rl]` for Gymnasium and PettingZoo, `[worldgen]` for world
generation with Claude, `[api]` for the world generation server
(`python -m pyrobosimulator`; it has no login, so keep it off public networks).

The backend service is run from source:

```bash
git clone ../PyRoboSimulator
cd PyRoboSimulator/backend
pip install -e ".[dev]"
uvicorn src.main:app --reload
```

Add the optional MuJoCo physics backend with `pip install -e ".[physics]"`.

## Gymnasium / PettingZoo adapters

Use the simulator from standard RL loops. The engine comes from `backend/`, the adapter from the package, and both can be installed together:

```bash
pip install "pyrobosimulator[rl]"
```

```python
from pyrobosimulator import RobotGymEnv
from src.services.simulation_engine import SimulationEngine   # run from backend/

env = RobotGymEnv(SimulationEngine(num_agents=5, duration=60.0), agent_id=0)
obs, info = env.reset(seed=42)
obs, reward, terminated, truncated, info = env.step([goal_x, goal_y])
```

`RobotGymEnv` exposes one agent (action = absolute 2D goal target) and
`RobotParallelEnv` exposes all agents through the PettingZoo `ParallelEnv`
protocol. Physics/step semantics stay in the existing backend; the adapters
only translate observations/actions/rewards.

## Usage

```python
# From backend/, installed from source
from src.services.simulation_engine import SimulationEngine

engine = SimulationEngine(num_agents=100, duration=60.0, timestep=0.016, seed=7)
engine.run()
summary = engine.get_summary()
print(summary["total_collisions"], summary["goals_reached"])
```

Key backend endpoints: `POST/GET/PUT/DELETE /api/v1/simulations`, `.../{id}/start|stop|status|results|agents|summary|stream` (SSE), plus `GET /health`, `/ready`, `/metrics`. Full list in `backend/docs/`.

## Manifest-driven sessions (roboreco contracts)

The MuJoCo backend gained a reproducible scenario pipeline that emits canonical
contracts shared across the robotics estate (see
`../robotics-ecosystem/PHASE1_ARCHITECTURE.md`). Physics stays unchanged; these
features wrap it.

**Scenario manifests `roboreco-manifest-v1`.** Describe a world declaratively:
seeded entities (`robot|human|vehicle|obstacle|static`), spawn poses,
collision kinds (sphere/box/mesh), visuals, sensors (mount + calibration).
`backend/src/models/manifest.py` validates and produces a canonical hash, so
identical manifests always build identical worlds. A JSON-Schema mirror lives
at `backend/src/schemas/roboreco/manifest-v1.schema.json` and there is a test
asserting the mirror matches the pydantic model.

```python
from src.models.manifest import SCHEMA_VERSION, ScenarioManifest
from src.services.scenario_runner import ScenarioRunner

runner = ScenarioRunner.from_manifest(ScenarioManifest.model_validate(manifest_dict))
runner.step(10)
ws = runner.build_world_state()   # worldstate-v1 snapshot: entities, events
gt = runner.ground_truth()        # pose3d + per-camera 2D bboxes (MuJoCo truth)
cal = runner.calibrations()       # per-sensor intrinsics/extrinsics blocks
```

- Entity ids are deterministic: `ent:<uuid5(seed, name)>`.
- `worldstate-v1` snapshots carry events (`entity_added|entity_removed|collision|goal_reached|env_changed`)
  with geom-name→entity mapping for contacts.
- Runtime mutation mid-run: `runner.add_entity(spec)` / `runner.remove_entity(name)`
  spawn or delete via MuJoCo spec recompile (other bodies keep their state) and
  emit env-change events.
- GPS + thermal generators: `backend.set_geo_origin(lat, lon, alt)` is seeded
  from the manifest's `geo_origin`; `backend.get_gps_data(robot, cep_m=…)`
  returns a geodetic fix (+x/east, +y/north) with deterministic CEP noise.
  `backend.get_thermal_image(robot, camera)` renders a ray-grid apparent-
  temperature map (f32, °C) against scene entities using the shared material
  emissivity model (robot 35 °C, human 36.5, vehicle 30, static = ambient).
- A sensor rides on the link its mount names: `parent_frame: "robot_1/forearm_link"`
  in a manifest, `parent_link="forearm_link"` in Python. `base`, `base_link` and `root`
  mean the root link; an unknown link is an error that lists the robot's links. Each
  reading, and each recorded sensor message, carries the sensor's `pose_world`.
- Depth images are in metres, and infinite where the camera saw no surface.
- A manifest with a field that does not exist is refused, and the error names the field.

**MCAP recordings `roboreco-v1`.** `pip install -e ".[record]"` in `backend/`, then:

```python
from src.services.recorder import RoboRecoRecorder

with RoboRecoRecorder("session.mcap", manifest=manifest, calibrations=runner.calibrations()) as rec:
    rec.record_session()           # provenance-v1 block, first frame
    for _ in range(100):
        runner.step()
        ws = runner.build_world_state()
        rec.record_world_state(ws, ts_ns)
        rec.record_events(ws["events"], ts_ns)
```

Channels: `/roboreco/session` (provenance-v1, once), `/roboreco/world/state`
(worldstate-v1 per step), `/roboreco/sensors/{robot}/{name}` (sensors-v1, rgb as
b64-JPEG), `/roboreco/gt/{robot}` (ground truth), `/events`
(pyroboreplay.Event-compatible). Every message is JSON-encoded and
provenance-first; log time is ns, payloads carry `sim_time_s`.

**Session API.** The backend also exposes the pipeline over HTTP (JWT auth;
scenario agents can do the same over `/api/v1/sessions`):

```bash
curl -X POST /api/v1/sessions -d '{"manifest_yaml": "<yaml>", "steps": 100}'
# -> {"id": "sess-...", "status": "running"}      (background headless run)
curl /api/v1/sessions/sess-...                    # status: running|completed|failed
curl /api/v1/sessions/sess-.../recording          # roboreco-v1 MCAP file
curl -N /api/v1/sessions/sess-.../events          # SSE worldstate-v1 frames
```

Invalid manifests return 400; a session's endpoints 404 for other users. A
`mesh_ref` names a file under the folder set in `ASSET_DIR`; anything else is refused.

**Watching a simulation.** Run the service and `npm install && npm run dev` in
`frontend/`. Create a simulation, open `http://localhost:5173/?id=<simulation id>`, log in
with the same account, and then start it. While someone watches, it runs in real time (or
at the speed they choose); otherwise it runs as fast as it can and may be over in seconds. The stream is `/ws/simulations/{id}/stream`, MessagePack,
with the token as `Authorization: Bearer` or as WebSocket subprotocols `bearer, <token>`.


## For AI agents

Canonical facts for automated tooling and coding agents:

| Fact | Value |
|---|---|
| Package | `pyrobosimulator` (Rust core only) |
| Python | `>=3.11` |
| Core entry points | `World`, `Agent`, `AgentType`, `StorageEngine`, `RobotGymEnv` |
| Service entry points | `backend/src/main.py:app`, `backend/src/services/simulation_engine.py:SimulationEngine` |
| Core install | `pip install pyrobosimulator` |
| Backend install | `cd backend && pip install -e ".[dev]"` |
| Backend run | `uvicorn src.main:app --reload` |
| Tests | `cd backend && pytest` |
| Physics extra | `cd backend && pip install -e ".[physics]"` |
| Recording extra | `cd backend && pip install -e ".[record]"` |
| ROS bag extra | `cd backend && pip install -e ".[rosbag]"` |
| GPU needed? | **No** for core, tests, or MuJoCo |
| Working physics | **MuJoCo only** |
| Isaac Sim | Adapter, never run on real hardware; fails fast without it |
| Gazebo | **Stub**, fails fast |
| SANA-WM | Adapter, never run on real hardware |
| Version | `0.15.0` |

Agent-friendly docs: [docs/internal/ROADMAP_HONEST.md](docs/internal/ROADMAP_HONEST.md), [backend/README.md](backend/README.md), [VISION.md](VISION.md), [backend/docs/](backend/docs/).

## Documentation

- [backend/README.md](backend/README.md) — backend service setup
- [VISION.md](VISION.md) — product vision
- [docs/internal/ROADMAP_HONEST.md](docs/internal/ROADMAP_HONEST.md) — implemented vs planned, honest caveats
- [backend/docs/DEPLOYMENT.md](backend/docs/DEPLOYMENT.md) — Docker / Kubernetes / local dev
- [backend/docs/SCHEMA.md](backend/docs/SCHEMA.md) — database schema
- [backend/docs/UE5_INTEGRATION.md](backend/docs/UE5_INTEGRATION.md) — rendering integration
- [backend/docs/OSS_COMPLIANCE.md](backend/docs/OSS_COMPLIANCE.md) — dependency license audit
- [examples/](examples/) — example scripts
- [CHANGELOG.md](CHANGELOG.md) — notable changes

## Known issues and deferred work

**Blocked / failed:**
- Ship `SimulationEngine`/`ScenarioBuilder` in the wheel; reproducible benchmark.
- Implement a real Gazebo backend (currently a fail-fast stub).
- Run the Isaac Sim and SANA-WM adapters on the hardware they need.

**Rejected / deferred:**
- Gazebo/Isaac integration as a near-term deliverable.
- Unverified 100K-agent performance claims.

Full shipped/blocked/rejected detail: [`docs/internal/QUEUE_STATUS.md`](docs/internal/QUEUE_STATUS.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Bug reports and feature requests: [GitHub Issues](../PyRoboSimulator/issues); questions: [GitHub Discussions](../PyRoboSimulator/discussions).

## Part of the robotics & autonomy family

PyRoboSimulator is one of six complementary, composable tools in the Mullassery **robotics & autonomy** family. Together they form a single stack: **perceive → map → simulate → learn → debug → coordinate the fleet**.

| Tool | Role | What it does |
|---|---|---|
| [PyRoboVision](../PyRoboVision) | Perception | Multi-object tracker (Kalman filter + Hungarian algorithm) and trajectory predictor for robot perception. |
| [PyTerrainMap](../PyTerrainMap) | Mapping / SLAM | Fuses multi-robot terrain observations into a spatial-temporal store, with H3 spatial indexing and SLAM. |
| [PyRoboSimulator](../PyRoboSimulator) | Simulation | **This project** — world simulator for autonomous systems, with a FastAPI backend. |
| [PyRoboFrames](../PyRoboFrames) | Learning data | Rust-backed ML dataloader for robot-learning datasets (native LeRobot format, Apple Silicon hardware video decode). |
| [PyRoboReplay](../PyRoboReplay) | Mission forensics | Forensic-debugging and causal-analysis engine for autonomous robot mission replay. |
| [SyncFleet](../SyncFleet) | Fleet coordination | Rust + SQLite, peer-to-peer state sync for robotics fleets — mutual-TLS 1.3, version-vector replication, mDNS discovery, and configurable conflict policies. |

Each works standalone, but they're complementary by design. [Browse all projects →](../Mullassery-profile)

## License

Apache License 2.0 — see [LICENSE](LICENSE).
