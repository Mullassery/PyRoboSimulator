"""Watch a running simulation over a WebSocket."""

import asyncio
import json
import logging
import math
from collections.abc import Awaitable
from typing import Any, Optional

import anyio
from fastapi import APIRouter, WebSocketDisconnect, status
from fastapi.websockets import WebSocket

from src.services.auth import AuthService

from . import simulations

logger = logging.getLogger(__name__)
router = APIRouter()

MIN_SPEED, MAX_SPEED = 0.1, 4.0


def _authenticate(websocket: WebSocket) -> tuple[Optional[int], Optional[str]]:
    """The user, and the subprotocol to confirm.

    The login token comes in the ``Authorization: Bearer`` header. Browsers
    cannot set it, so they offer the subprotocols ``bearer`` and the token.
    It is not taken from the URL, which ends up in logs.
    """
    scheme, _, token = websocket.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer":
        return AuthService.decode_token(token.strip()), None
    offered = websocket.scope.get("subprotocols") or []
    if len(offered) == 2 and offered[0] == "bearer":
        return AuthService.decode_token(offered[1]), "bearer"
    return None, None


@router.websocket("/ws/simulations/{simulation_id}/stream")
async def websocket_stream(websocket: WebSocket, simulation_id: int) -> None:
    """Stream the frames of one of the user's own simulations.

    Needs a login (see ``_authenticate``); anything else is refused, without
    saying whether the simulation exists.

    While someone watches, the simulation runs in real time, times the speed.
    The viewer can send JSON commands: ``{"type": "pause"}``, ``{"type":
    "play"}`` and ``{"type": "speed", "payload": {"speed": 2}}`` (0.1 to 4).
    Others, such as the camera mode, only concern the browser and are ignored.

    Each message is a MessagePack map:
    {
        "type": "frame",
        "frame_id": int,
        "timestamp_ms": float,  # simulated time
        "agents": [{"id", "pos": [x, y, z], "rot": [0, 0, yaw], "vel", "state", "traj"}],
        "events": [{"id", "type", "agent_id", "pos", "timestamp_ms", "data"}],  # since last frame
        "sensors": {},
        "obstacles": [{"id", "pos", "size", "type"}]
    }
    """
    user_id, subprotocol = _authenticate(websocket)
    sim = simulations.simulations_db.get(simulation_id)
    if user_id is None or sim is None or sim["user_id"] != user_id:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept(subprotocol=subprotocol)
    playback: simulations.Playback = sim["playback"]
    playback.join()
    disconnected = False
    try:
        async with anyio.create_task_group() as group:

            async def run(work: Awaitable[None]) -> None:
                nonlocal disconnected
                try:
                    await work
                except WebSocketDisconnect:
                    disconnected = True
                group.cancel_scope.cancel()  # one is over, so is the other

            group.start_soon(run, _send_frames(websocket, simulation_id, sim))
            group.start_soon(run, _receive_commands(websocket, playback))
    finally:
        playback.leave()
    if not disconnected:  # the simulation was deleted
        await websocket.close()


async def _send_frames(websocket: WebSocket, simulation_id: int, sim: dict[str, Any]) -> None:
    """Send new frames until the simulation is deleted."""
    run, last = None, -1
    while simulations.simulations_db.get(simulation_id) is sim:
        if sim["run"] is not run:  # started (again)
            run, last = sim["run"], -1
        for number, data in list(run.frames) if run else ():
            if number > last:
                await websocket.send_bytes(data)
                last = number
        await asyncio.sleep(simulations.FRAME_INTERVAL / 2)


async def _receive_commands(websocket: WebSocket, playback: simulations.Playback) -> None:
    while True:
        text = await websocket.receive_text()
        try:
            command = json.loads(text)
            kind = command["type"]
            if kind in ("play", "resume"):
                playback.playing = True
            elif kind == "pause":
                playback.playing = False
            elif kind == "speed":
                speed = float(command["payload"]["speed"])
                if math.isfinite(speed):
                    playback.speed = max(MIN_SPEED, min(MAX_SPEED, speed))
        except (ValueError, KeyError, TypeError):
            logger.warning("Ignored an invalid command from a viewer")
