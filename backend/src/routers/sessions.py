"""Session management endpoints: manifest-driven headless simulation runs.

POST /api/v1/sessions  {manifest_yaml, steps} -> background ScenarioRunner run
GET  /api/v1/sessions/{id}            -> status
GET  /api/v1/sessions/{id}/recording  -> roboreco-v1 MCAP (streamed)
GET  /api/v1/sessions/{id}/events     -> SSE of live worldstate-v1 frames
"""

import asyncio
import json
import os
import tempfile
import uuid
from collections.abc import AsyncGenerator

import yaml
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from src.config.settings import Settings
from src.models.manifest import ScenarioManifest
from src.services.auth import get_current_user_id
from src.services.scenario_runner import confine_assets

router = APIRouter(prefix="/sessions", tags=["Sessions"])

_sessions_db: dict[str, dict] = {}


def reset_sessions_store() -> None:
    _sessions_db.clear()


class SessionCreate(BaseModel):
    manifest_yaml: str = Field(..., min_length=8)
    steps: int | None = Field(None, ge=1, le=100_000)


def _get_owned_session(session_id: str, user_id: int) -> dict:
    """Look up a session, scoped to its owner (404, not 403, for foreign ids)."""
    session = _sessions_db.get(session_id)
    if session is None or session["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


def _parse_manifest(manifest_yaml: str) -> ScenarioManifest:
    try:
        data = yaml.safe_load(manifest_yaml)
        if not isinstance(data, dict):
            raise ValueError("manifest_yaml must be a YAML mapping")
        return ScenarioManifest.model_validate(data)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"invalid manifest: {exc}")


def _default_steps(manifest: ScenarioManifest) -> int:
    return max(1, min(int(manifest.duration_s / manifest.timestep_s), 1000))


async def _run_session(record: dict) -> None:
    """Drive one headless ScenarioRunner run in a worker thread + record it."""
    try:
        from src.services.recorder import RoboRecoRecorder
        from src.services.scenario_runner import ScenarioRunner

        def run_blocking() -> str:
            manifest = record["manifest"]
            runner = ScenarioRunner.from_manifest(record["runnable"])
            rec_path = os.path.join(tempfile.gettempdir(), f"roboreco_{record['id']}.mcap")
            with RoboRecoRecorder(
                rec_path, manifest=manifest, calibrations=runner.calibrations()
            ) as rec:
                rec.record_session()
                for _ in range(record["steps_requested"]):
                    runner.step()
                    ws = runner.build_world_state()
                    # same channel set as every other producer: world state,
                    # events, ground truth, sensors at their manifest rates;
                    # log times are epoch ns anchored by the recorder
                    runner.record_step(rec, world_state=ws)
                    record["frames"].append(ws)
                    record["steps_done"] += 1
            return rec_path

        loop = asyncio.get_event_loop()
        record["recording_path"] = await loop.run_in_executor(None, run_blocking)
        record["status"] = "completed"
    except Exception as exc:  # noqa: BLE001 - failure surfaces in session status
        record["status"] = "failed"
        record["error"] = f"{type(exc).__name__}: {exc}"


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_session(
    req: SessionCreate,
    user_id: int = Depends(get_current_user_id),
) -> dict:
    """Start a headless manifest-driven session; returns immediately."""
    manifest = _parse_manifest(req.manifest_yaml)
    try:
        runnable = confine_assets(manifest, Settings().ASSET_DIR)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    session_id = f"sess-{uuid.uuid4().hex[:12]}"
    steps = req.steps if req.steps is not None else _default_steps(manifest)
    record = {
        "id": session_id,
        "user_id": user_id,
        "scenario_id": manifest.scenario_id,
        "world_id": manifest.world_id,
        "manifest": manifest,
        "runnable": runnable,
        "status": "running",
        "steps_requested": steps,
        "steps_done": 0,
        "frames": [],
        "recording_path": None,
        "error": None,
    }
    _sessions_db[session_id] = record
    asyncio.create_task(_run_session(record))
    return {"id": session_id, "status": "running"}


@router.get("/{session_id}")
async def get_session(
    session_id: str,
    user_id: int = Depends(get_current_user_id),
) -> dict:
    record = _get_owned_session(session_id, user_id)
    return {
        "id": record["id"],
        "scenario_id": record["scenario_id"],
        "status": record["status"],
        "steps_requested": record["steps_requested"],
        "steps_done": record["steps_done"],
        "error": record["error"],
    }


@router.get("/{session_id}/recording")
async def get_recording(
    session_id: str,
    user_id: int = Depends(get_current_user_id),
) -> FileResponse:
    record = _get_owned_session(session_id, user_id)
    path = record["recording_path"]
    if path is None or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Recording not available")
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"{session_id}.mcap",
    )


@router.get("/{session_id}/events")
async def stream_events(
    session_id: str,
    user_id: int = Depends(get_current_user_id),
) -> StreamingResponse:
    record = _get_owned_session(session_id, user_id)

    async def event_generator() -> AsyncGenerator[str, None]:
        sent = 0
        while True:
            while sent < len(record["frames"]):
                yield "data: " + json.dumps(record["frames"][sent]) + "\n\n"
                sent += 1
            if record["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.02)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
