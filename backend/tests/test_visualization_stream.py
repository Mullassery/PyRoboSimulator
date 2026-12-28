"""Watching a simulation: who may, what arrives, and what the controls do."""

import time

import anyio
import msgpack
import pytest

pytest.importorskip("httpx")

from starlette.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from src.main import app  # noqa: E402

API = "/api/v1/simulations"


@pytest.fixture
def client():
    with TestClient(app) as client:
        yield client


def login(client, name="viewer"):
    account = {"email": f"{name}@example.com", "password": "correct-horse-battery-staple"}
    client.post("/api/v1/auth/register", json=account)
    return client.post("/api/v1/auth/login", json=account).json()["access_token"]


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def create(client, token, **over):
    body = {"name": "run", "num_agents": 20, "duration": 60.0, **over}
    return client.post(API, json=body, headers=bearer(token)).json()["id"]


def call(client, token, sim_id, what, method="post"):
    response = getattr(client, method)(f"{API}/{sim_id}/{what}", headers=bearer(token))
    assert response.status_code < 300, response.text
    return response.json()


def watch(client, sim_id, token):
    url = f"/ws/simulations/{sim_id}/stream"
    return client.websocket_connect(url, headers=bearer(token))


def frame(ws):
    async def receive():
        with anyio.fail_after(10):  # without a frame, fail instead of hanging
            return await ws._send_rx.receive()

    message = ws.portal.call(receive)
    ws._raise_on_close(message)
    return msgpack.unpackb(message["bytes"])


def test_only_the_owner_may_watch(client):
    owner, other = login(client), login(client, "other")
    sim_id = create(client, owner)
    url = f"/ws/simulations/{sim_id}/stream"
    attempts = [
        (url, {}),
        (url, {"headers": bearer("nonsense")}),
        (url, {"headers": bearer(other)}),
        (url, {"subprotocols": ["bearer", other]}),
        (url, {"subprotocols": [owner]}),
        (f"{url}?token={owner}", {}),
        ("/ws/simulations/999/stream", {"headers": bearer(owner)}),
    ]
    for path, options in attempts:
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(path, **options):
                pass
        assert refused.value.code == 1008


def test_browser_login_uses_the_subprotocol(client):
    token = login(client)
    sim_id = create(client, token)
    with client.websocket_connect(
        f"/ws/simulations/{sim_id}/stream", subprotocols=["bearer", token]
    ) as ws:
        assert ws.accepted_subprotocol == "bearer"
        call(client, token, sim_id, "start")
        assert len(frame(ws)["agents"]) == 20
        call(client, token, sim_id, "stop")


def test_frames_follow_the_run_in_real_time(client):
    token = login(client)
    sim_id = create(client, token)
    with watch(client, sim_id, token) as ws:
        call(client, token, sim_id, "start")
        frames = [frame(ws)]
        began = time.monotonic()
        while not frames or frames[-1]["timestamp_ms"] - frames[0]["timestamp_ms"] < 500:
            frames.append(frame(ws))
        # Not the whole minute at once. A busy computer may take longer.
        assert time.monotonic() - began > 0.3
        assert [f["frame_id"] for f in frames] == list(range(len(frames)))
        assert frames[0]["agents"][0]["pos"] != frames[-1]["agents"][0]["pos"]
        assert frames[0]["obstacles"]
        assert frames[0]["bounds"] == [0, 1000, 0, 1000]
        call(client, token, sim_id, "stop")


def test_pause_play_and_speed(client):
    token = login(client)
    sim_id = create(client, token)

    def progress():
        return call(client, token, sim_id, "status", "get")["progress"] * 60

    def rate(seconds=0.4):
        began, first = time.monotonic(), progress()
        time.sleep(seconds)
        return (progress() - first) / (time.monotonic() - began)

    def wait_for_rate(wanted):
        """A busy computer delays commands and slows a run, but cannot speed it up."""
        for _ in range(50):
            now = rate()
            assert now < 5.5
            if wanted(now):
                return
        pytest.fail(f"the rate stayed at {now}")

    with watch(client, sim_id, token) as ws:
        call(client, token, sim_id, "start")
        frame(ws)
        ws.send_json({"type": "pause"})
        wait_for_rate(lambda now: now == 0)
        assert rate() == 0
        ws.send_text("not json")  # must not end the connection
        ws.send_json([1])
        ws.send_json({"type": "speed", "payload": {"speed": "nan"}})
        ws.send_json({"type": "speed", "payload": {"speed": 4}})
        ws.send_json({"type": "play"})
        wait_for_rate(lambda now: now > 1.5)  # out of reach at normal speed
        ws.send_json({"type": "pause"})
        wait_for_rate(lambda now: now == 0)
    # The viewer left a paused run: it carries on, at full speed
    for _ in range(600):
        if call(client, token, sim_id, "status", "get")["status"] == "completed":
            break
        time.sleep(0.05)
    assert progress() == 60


def test_watching_does_not_change_the_result(client):
    token = login(client)
    seen, results = set(), []
    for watched in (True, False):
        sim_id = create(client, token, num_agents=150, duration=1.0, seed=7)
        if watched:
            with watch(client, sim_id, token) as ws:
                call(client, token, sim_id, "start")
                while True:
                    f = frame(ws)
                    ids = [e["id"] for e in f["events"]]
                    assert not seen & set(ids)  # each event arrives once
                    seen |= set(ids)
                    if f["timestamp_ms"] >= 990:
                        break
        else:
            call(client, token, sim_id, "start")
        for _ in range(200):
            if call(client, token, sim_id, "status", "get")["status"] == "completed":
                break
            time.sleep(0.02)
        summary = call(client, token, sim_id, "summary", "get")
        results.append((summary["total_collisions"], summary["average_agent_velocity"]))
    assert results[0] == results[1]


def test_a_finished_run_shows_its_last_frame(client):
    token = login(client)
    sim_id = create(client, token, duration=1.0)
    call(client, token, sim_id, "start")
    while call(client, token, sim_id, "status", "get")["status"] == "running":
        time.sleep(0.02)
    with watch(client, sim_id, token) as ws:
        assert frame(ws)["timestamp_ms"] == pytest.approx(992, abs=20)
        client.delete(f"{API}/{sim_id}", headers=bearer(token))
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()
