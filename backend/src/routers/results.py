"""Results and events streaming endpoints, for the owner of the simulation."""

import asyncio
import json
from typing import Any, AsyncGenerator, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse

from src.models import EventBatch, EventResponse, EventType, SimulationStatus, SimulationSummary
from src.services.auth import get_current_user_id

# Relative, so that both ways this package is imported share one store.
from .simulations import _get_owned_simulation

router = APIRouter(prefix="/simulations", tags=["Results"])


def _involves(event: dict[str, Any], agent_id: Optional[int]) -> bool:
    return agent_id is None or agent_id in event["data"]["agent_ids"]


@router.get("/{sim_id}/results", response_model=EventBatch)
async def get_results(
    sim_id: int,
    agent_id: Optional[int] = Query(None, description="Filter by agent ID"),
    event_type: Optional[EventType] = Query(None, description="Filter by event type"),
    limit: int = Query(100, ge=1, le=10000),
    offset: int = Query(0, ge=0),
    user_id: int = Depends(get_current_user_id),
) -> EventBatch:
    """Fetch the collisions and reached goals so far, oldest first.

    Query parameters:
    - agent_id: Only events this agent was in, as either party of a collision
    - event_type: Filter by event type
    - limit: Results per page (1-10000, default 100)
    - offset: Skip N results

    Returns:
        Paginated list of events; empty for a simulation that was not started
    """
    found = [
        e
        for e in list(_get_owned_simulation(sim_id, user_id)["run"].events)
        if _involves(e, agent_id) and (event_type is None or e["event_type"] == event_type.value)
    ]
    return EventBatch(
        events=[EventResponse(**e) for e in found[offset : offset + limit]],
        total=len(found),
        offset=offset,
        limit=limit,
        has_more=offset + limit < len(found),
    )


@router.get("/{sim_id}/agents", response_model=list[dict])
async def get_agents(
    sim_id: int, user_id: int = Depends(get_current_user_id)
) -> list[dict[str, Any]]:
    """Get where every agent is now, or was at the end.

    Returns:
        List of agents with position, velocity and state; empty before the start
    """
    engine = _get_owned_simulation(sim_id, user_id)["run"].engine
    if engine is None:
        return []
    return [
        {**engine.get_agent_state(agent_id), "state": agent.state}
        for agent_id, agent in engine.agents.items()
    ]


@router.get("/{sim_id}/summary", response_model=SimulationSummary)
async def get_summary(
    sim_id: int, user_id: int = Depends(get_current_user_id)
) -> SimulationSummary:
    """Get aggregate statistics for simulation, so far or at the end."""
    run = _get_owned_simulation(sim_id, user_id)["run"]
    events, engine = list(run.events), run.engine
    speeds = [a.velocity.magnitude() for a in engine.agents.values()] if engine else []
    return SimulationSummary(
        simulation_id=sim_id,
        total_events=len(events),
        total_collisions=sum(e["event_type"] == "collision" for e in events),
        goals_reached=sum(e["event_type"] == "goal_reached" for e in events),
        simulation_duration=engine.current_time if engine else 0.0,
        average_agent_velocity=sum(speeds) / len(speeds) if speeds else 0.0,
    )


@router.get("/{sim_id}/stream")
async def stream_results(
    sim_id: int,
    agent_id: Optional[int] = Query(None),
    user_id: int = Depends(get_current_user_id),
) -> StreamingResponse:
    """Stream events as they happen (Server-Sent Events), until the run ends.

    Query parameters:
    - agent_id: Filter events by agent ID

    Returns:
        SSE stream of events with Content-Type: text/event-stream
    """
    sim = _get_owned_simulation(sim_id, user_id)

    async def event_generator() -> AsyncGenerator[str, None]:
        run, sent, quiet = sim["run"], 0, 0
        events = run.events
        while True:
            running = (
                sim["run"] is run and sim["status"] == SimulationStatus.RUNNING
            )  # before looking for the last ones
            while sent < len(events):
                if _involves(events[sent], agent_id):
                    yield f"data: {json.dumps(events[sent])}\n\n"
                sent += 1
            if not running:
                return
            quiet = (quiet + 1) % 300
            if quiet == 0:  # every 15 seconds, so that proxies keep it open
                yield ": keepalive\n\n"
            await asyncio.sleep(0.05)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
