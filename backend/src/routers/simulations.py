"""Simulation management endpoints.

A started simulation runs ``SimulationEngine`` in a worker thread. Everything is
kept in this process's memory, so it is gone after a restart.
"""

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Event as Flag
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from src.models import (
    SimulationCreate,
    SimulationListResponse,
    SimulationResponse,
    SimulationStatus,
    SimulationUpdate,
)
from src.services.auth import get_current_user_id
from src.services.simulation_engine import SimulationEngine
from src.services.visualization_integration import VisualizationStreamer

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/simulations", tags=["Simulations"])

TIMESTEP = 0.016
#: The engine compares every pair of agents in every step. Beyond this a run
#: takes more than ten minutes or so, and is refused.
MAX_COMPARISONS = 3_000_000_000
#: Shortest time between two frames for viewers.
FRAME_INTERVAL = 1 / 30


@dataclass
class Playback:
    """How a simulation is being watched. It has no effect on the results.

    With no viewers a run goes as fast as it can. With viewers it goes at
    ``speed`` times real time, and waits while paused.
    """

    viewers: int = 0
    playing: bool = True
    speed: float = 1.0

    def join(self) -> None:
        self.viewers += 1

    def leave(self) -> None:
        self.viewers -= 1
        if not self.viewers:  # nobody is left who could press play
            self.playing, self.speed = True, 1.0

    def wait(self, stop: Flag, due: float) -> float:
        """Wait until the next step is due. Returns when the one after it is."""
        while self.viewers and not stop.is_set():
            delay = due - time.monotonic() if self.playing else 0.05
            if delay <= 0:
                break
            stop.wait(min(delay, 0.05))
        # Up to 0.1 s of lost time is caught up, a pause is not
        return max(due, time.monotonic() - 0.1) + TIMESTEP / self.speed


@dataclass
class Run:
    """One start of a simulation. Starting it again after a stop makes another."""

    engine: Optional[SimulationEngine] = None
    events: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    steps_done: int = 0
    #: The latest frames for viewers, as (number, MessagePack bytes)
    frames: deque[tuple[int, bytes]] = field(default_factory=lambda: deque(maxlen=30))
    stop: Flag = field(default_factory=Flag)
    task: Optional["asyncio.Task[None]"] = None


# In-memory storage for demo (Task #11 will use database)
simulations_db: dict[int, dict] = {}
next_sim_id = 1


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _steps(sim: dict[str, Any]) -> int:
    return max(1, round(sim["duration"] / TIMESTEP))


def _simulate(sim: dict[str, Any], run: Run) -> None:
    """Run to the end, or until stopped. Runs in a worker thread."""
    engine = SimulationEngine(
        num_agents=sim["num_agents"],
        duration=sim["duration"],
        timestep=TIMESTEP,
        seed=sim["seed"],
    )
    run.engine = engine
    playback: Playback = sim["playback"]
    streamer = VisualizationStreamer(engine, sim["id"])
    unseen: list[Any] = []  # events since the last frame
    next_frame = 0.0

    def capture() -> None:
        frame = streamer._capture_frame(unseen)
        frame.timestamp_ms = engine.current_time * 1000
        run.frames.append((streamer.frame_id, frame.to_msgpack()))
        streamer.frame_id += 1
        unseen.clear()

    due = time.monotonic()
    for _ in range(_steps(sim)):
        due = playback.wait(run.stop, due)
        if run.stop.is_set():
            break
        for event in engine.step():
            if event.event_type != "step_complete":  # says nothing progress does not
                run.events.append(
                    {
                        "id": event.id,
                        "agent_id": event.agent_ids[0] if event.agent_ids else None,
                        "timestamp": event.timestamp,
                        "event_type": event.event_type,
                        "data": {**event.data, "agent_ids": event.agent_ids},
                    }
                )
                unseen.append(event)
        run.steps_done += 1
        started = time.monotonic()
        if not playback.viewers:
            unseen.clear()
        elif started >= next_frame:
            capture()
            # Large worlds get fewer frames, so that they do not slow the run
            next_frame = started + max(FRAME_INTERVAL, 4 * (time.monotonic() - started))
    capture()  # how it ended, also for whoever looks later


async def _supervise(sim: dict[str, Any], run: Run) -> None:
    status = SimulationStatus.COMPLETED
    try:
        await asyncio.get_running_loop().run_in_executor(None, _simulate, sim, run)
    except Exception as exc:  # noqa: BLE001 - reported in the simulation's status
        logger.exception("Simulation %s failed", sim["id"])
        status = SimulationStatus.FAILED
        run.errors.append(f"{type(exc).__name__}: {exc}")
    if not run.stop.is_set():
        sim.update(status=status, completed_at=_now(), updated_at=_now())


def stop_all() -> None:
    """Stop every running simulation, so that the server can exit."""
    for sim in simulations_db.values():
        sim["run"].stop.set()


def _get_owned_simulation(sim_id: int, user_id: int) -> dict:
    """Look up a simulation, scoped to its owner.

    A simulation belonging to another user is reported as 404 rather than 403
    so requests can't be used to enumerate other users' simulation IDs.
    """
    sim = simulations_db.get(sim_id)
    if sim is None or sim["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="Simulation not found")
    return sim


@router.post("", response_model=SimulationResponse, status_code=201)
async def create_simulation(
    req: SimulationCreate,
    user_id: int = Depends(get_current_user_id),
) -> SimulationResponse:
    """Create a new simulation.

    Request body:
    - name: Simulation name (required)
    - scenario_id: Not available yet; POST /sessions runs scenario manifests
    - num_agents: Number of agents (1-1,000,000)
    - duration: Simulation duration in seconds (max 3600)
    - seed: Same seed, same run (default 42)

    Returns:
        Newly created simulation with ID and status 'created'

    Raises:
        401: Missing or invalid authentication
        400: Invalid request (bad agent count, duration, etc.), or a scenario_id
    """
    global next_sim_id

    if req.scenario_id is not None:
        raise HTTPException(
            status_code=400,
            detail="scenario_id is not available here; POST /sessions runs scenario manifests",
        )

    if req.num_agents < 1 or req.num_agents > 1_000_000:
        raise HTTPException(
            status_code=400,
            detail="num_agents must be between 1 and 1,000,000",
        )

    if req.duration <= 0 or req.duration > 3600:
        raise HTTPException(
            status_code=400,
            detail="duration must be between 0 and 3600 seconds",
        )

    sim_id = next_sim_id
    next_sim_id += 1

    sim = {
        "id": sim_id,
        "user_id": user_id,
        "scenario_id": req.scenario_id,
        "name": req.name,
        "status": SimulationStatus.CREATED,
        "num_agents": req.num_agents,
        "duration": req.duration,
        "seed": req.seed,
        "started_at": None,
        "completed_at": None,
        "created_at": _now(),
        "updated_at": _now(),
        "run": Run(),
        "playback": Playback(),
    }

    simulations_db[sim_id] = sim
    return SimulationResponse(**sim)


@router.get("", response_model=SimulationListResponse)
async def list_simulations(
    limit: int = Query(20, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    status: Optional[SimulationStatus] = Query(None),
    user_id: int = Depends(get_current_user_id),
) -> SimulationListResponse:
    """List the authenticated user's simulations (paginated).

    Query parameters:
    - limit: Items per page (1-1000, default 20)
    - offset: Skip N items (default 0)
    - status: Filter by status (created, running, completed, failed, cancelled)

    Returns:
        Paginated list of simulations belonging to the authenticated user

    Raises:
        401: Missing or invalid authentication
    """
    # Scope to the authenticated user, then filter by status if provided
    filtered = [s for s in simulations_db.values() if s["user_id"] == user_id]
    if status:
        filtered = [s for s in filtered if s["status"] == status]

    # Convert to list and sort by created_at descending
    all_sims = sorted(filtered, key=lambda s: s["created_at"], reverse=True)

    # Paginate
    total = len(all_sims)
    sims = all_sims[offset : offset + limit]

    return SimulationListResponse(
        simulations=[SimulationResponse(**s) for s in sims],
        total=total,
        offset=offset,
        limit=limit,
        has_more=offset + limit < total,
    )


@router.get("/{sim_id}", response_model=SimulationResponse)
async def get_simulation(
    sim_id: int, user_id: int = Depends(get_current_user_id)
) -> SimulationResponse:
    """Get simulation details by ID.

    Args:
        sim_id: Simulation ID

    Returns:
        Simulation object with all fields

    Raises:
        401: Missing or invalid authentication
        404: Simulation not found (or not owned by the authenticated user)
    """
    sim = _get_owned_simulation(sim_id, user_id)
    return SimulationResponse(**sim)


@router.put("/{sim_id}", response_model=SimulationResponse)
async def update_simulation(
    sim_id: int,
    req: SimulationUpdate,
    user_id: int = Depends(get_current_user_id),
) -> SimulationResponse:
    """Update simulation (only name can be changed).

    Args:
        sim_id: Simulation ID
        req: Update request with new name

    Returns:
        Updated simulation

    Raises:
        401: Missing or invalid authentication
        404: Simulation not found (or not owned by the authenticated user)
        400: Cannot update running simulation
    """
    sim = _get_owned_simulation(sim_id, user_id)

    if sim["status"] == SimulationStatus.RUNNING:
        raise HTTPException(
            status_code=400,
            detail="Cannot update running simulation",
        )

    if req.name:
        sim["name"] = req.name
        sim["updated_at"] = _now()

    return SimulationResponse(**sim)


@router.delete("/{sim_id}", status_code=204)
async def delete_simulation(sim_id: int, user_id: int = Depends(get_current_user_id)) -> None:
    """Delete simulation by ID.

    Args:
        sim_id: Simulation ID

    Raises:
        401: Missing or invalid authentication
        404: Simulation not found (or not owned by the authenticated user)
        400: Cannot delete running simulation
    """
    sim = _get_owned_simulation(sim_id, user_id)

    if sim["status"] == SimulationStatus.RUNNING:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete running simulation",
        )

    del simulations_db[sim_id]


@router.post("/{sim_id}/start", response_model=SimulationResponse, status_code=202)
async def start_simulation(
    sim_id: int, user_id: int = Depends(get_current_user_id)
) -> SimulationResponse:
    """Start simulation execution.

    Args:
        sim_id: Simulation ID

    Returns:
        Simulation with status changed to 'running'

    Raises:
        401: Missing or invalid authentication
        404: Simulation not found (or not owned by the authenticated user)
        400: Already running or completed, or too large for this engine
    """
    sim = _get_owned_simulation(sim_id, user_id)

    if sim["status"] in [SimulationStatus.RUNNING, SimulationStatus.COMPLETED]:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot start simulation with status: {sim['status']}",
        )

    agents = sim["num_agents"]
    if agents * (agents - 1) // 2 * _steps(sim) > MAX_COMPARISONS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{agents} agents for {sim['duration']:g} seconds is too large for this engine, "
                "which compares every pair of agents in every step. "
                "Use fewer agents or a shorter duration."
            ),
        )

    run = sim["run"] = Run()
    sim.update(
        status=SimulationStatus.RUNNING,
        started_at=_now(),
        completed_at=None,
        updated_at=_now(),
    )
    run.task = asyncio.create_task(_supervise(sim, run))

    return SimulationResponse(**sim)


@router.post("/{sim_id}/stop", response_model=SimulationResponse)
async def stop_simulation(
    sim_id: int, user_id: int = Depends(get_current_user_id)
) -> SimulationResponse:
    """Stop simulation execution.

    Args:
        sim_id: Simulation ID

    Returns:
        Simulation with status changed to 'cancelled'

    Raises:
        401: Missing or invalid authentication
        404: Simulation not found (or not owned by the authenticated user)
        400: Simulation not running
    """
    sim = _get_owned_simulation(sim_id, user_id)

    if sim["status"] != SimulationStatus.RUNNING:
        raise HTTPException(
            status_code=400,
            detail="Simulation is not running",
        )

    sim["run"].stop.set()
    sim.update(status=SimulationStatus.CANCELLED, completed_at=_now(), updated_at=_now())

    return SimulationResponse(**sim)


@router.get("/{sim_id}/status", response_model=dict)
async def get_simulation_status(sim_id: int, user_id: int = Depends(get_current_user_id)) -> dict:
    """Get simulation status.

    Args:
        sim_id: Simulation ID

    Returns:
        Status and progress information

    Raises:
        401: Missing or invalid authentication
        404: Simulation not found (or not owned by the authenticated user)
    """
    sim = _get_owned_simulation(sim_id, user_id)

    return {
        "id": sim["id"],
        "status": sim["status"],
        "progress": round(sim["run"].steps_done / _steps(sim), 4),
        "events_recorded": len(sim["run"].events),
        "errors": sim["run"].errors,
    }
