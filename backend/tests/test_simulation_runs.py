"""A started simulation really runs, and only its owner sees what happened."""

import asyncio
import json

import numpy as np
import pytest

pytest.importorskip("httpx")

API = "/api/v1/simulations"


async def _create(client, headers, **over):
    body = {"name": "run", "num_agents": 40, "duration": 2.0, **over}
    response = await client.post(API, json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _finish(client, headers, sim_id):
    assert (await client.post(f"{API}/{sim_id}/start", headers=headers)).status_code == 202
    for _ in range(600):
        state = (await client.get(f"{API}/{sim_id}/status", headers=headers)).json()
        if state["status"] != "running":
            return state
        await asyncio.sleep(0.05)
    raise AssertionError("still running")


async def _get(client, headers, sim_id, what):
    response = await client.get(f"{API}/{sim_id}/{what}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _other_user(client):
    account = {"email": "other@example.com", "password": "correct-horse-battery-staple"}
    await client.post("/api/v1/auth/register", json=account)
    token = (await client.post("/api/v1/auth/login", json=account)).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_run_completes_and_matches_the_engine(client, auth_headers):
    from src.services.simulation_engine import SimulationEngine

    sim_id = await _create(client, auth_headers, seed=7, num_agents=150)
    state = await _finish(client, auth_headers, sim_id)
    assert state["status"] == "completed" and state["progress"] == 1.0 and state["errors"] == []

    engine = SimulationEngine(num_agents=150, duration=2.0, seed=7)
    for _ in range(125):
        engine.step()
    summary = await _get(client, auth_headers, sim_id, "summary")
    assert summary["total_collisions"] == engine.total_collisions
    assert summary["goals_reached"] == engine.goals_reached
    assert summary["simulation_duration"] == pytest.approx(2.0)
    speeds = [a.velocity.magnitude() for a in engine.agents.values()]
    assert summary["average_agent_velocity"] == pytest.approx(np.mean(speeds))
    agents = await _get(client, auth_headers, sim_id, "agents")
    assert [a["position"]["x"] for a in agents] == [a.position.x for a in engine.agents.values()]


@pytest.mark.asyncio
async def test_events_filter_page_and_stream(client, auth_headers):
    sim_id = await _create(client, auth_headers, num_agents=300)
    await _finish(client, auth_headers, sim_id)
    everything = await _get(client, auth_headers, sim_id, "results?limit=10000")
    hits = [e for e in everything["events"] if e["event_type"] == "collision"]
    assert hits, "300 agents should touch at least once"
    second = hits[0]["data"]["agent_ids"][1]
    mine = await _get(client, auth_headers, sim_id, f"results?agent_id={second}")
    assert hits[0]["id"] in [e["id"] for e in mine["events"]]
    page = await _get(client, auth_headers, sim_id, "results?limit=1")
    assert len(page["events"]) == 1 and page["has_more"] == (everything["total"] > 1)

    stream = await client.get(f"{API}/{sim_id}/stream", headers=auth_headers)
    sent = [json.loads(x[6:]) for x in stream.text.split("\n\n") if x.startswith("data: ")]
    assert [e["id"] for e in sent] == [e["id"] for e in everything["events"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["results", "summary", "agents", "stream"])
async def test_results_are_the_owners_only(client, auth_headers, what):
    sim_id = await _create(client, auth_headers)
    assert (await client.get(f"{API}/{sim_id}/{what}")).status_code == 401
    other = await _other_user(client)
    assert (await client.get(f"{API}/{sim_id}/{what}", headers=other)).status_code == 404


@pytest.mark.asyncio
async def test_stop_then_start_again(client, auth_headers):
    sim_id = await _create(client, auth_headers, num_agents=200, duration=100.0)
    await client.post(f"{API}/{sim_id}/start", headers=auth_headers)
    await asyncio.sleep(0.3)
    stopped = await client.post(f"{API}/{sim_id}/stop", headers=auth_headers)
    assert stopped.json()["status"] == "cancelled"
    await asyncio.sleep(0.3)
    first = (await client.get(f"{API}/{sim_id}/status", headers=auth_headers)).json()
    assert first["status"] == "cancelled" and first["progress"] < 1
    await asyncio.sleep(0.2)
    later = (await client.get(f"{API}/{sim_id}/status", headers=auth_headers)).json()
    assert later["progress"] == first["progress"], "it kept running after the stop"
    again = await client.post(f"{API}/{sim_id}/start", headers=auth_headers)
    assert again.status_code == 202 and again.json()["completed_at"] is None


@pytest.mark.asyncio
async def test_too_large_a_run_and_scenario_id_are_refused(client, auth_headers):
    sim_id = await _create(client, auth_headers, num_agents=1_000_000, duration=3600)
    refused = await client.post(f"{API}/{sim_id}/start", headers=auth_headers)
    assert refused.status_code == 400 and "too large" in refused.json()["detail"]
    body = {"name": "x", "num_agents": 1, "duration": 1, "scenario_id": 3}
    assert (await client.post(API, json=body, headers=auth_headers)).status_code == 400


@pytest.mark.asyncio
async def test_a_failure_is_reported(client, auth_headers, monkeypatch):
    from routers import simulations

    def broken(**_):
        raise RuntimeError("no engine")

    monkeypatch.setattr(simulations, "SimulationEngine", broken)
    sim_id = await _create(client, auth_headers)
    state = await _finish(client, auth_headers, sim_id)
    assert state["status"] == "failed" and state["errors"] == ["RuntimeError: no engine"]
