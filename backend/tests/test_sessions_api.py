"""Task 2.7: /api/v1/sessions — manifest-driven headless runs with recording."""

import asyncio
import json

import pytest
import yaml

from src.routers.sessions import reset_sessions_store

pytestmark = pytest.mark.asyncio

MANIFEST_YAML = yaml.safe_dump(
    {
        "schema_version": "roboreco-manifest-v1",
        "scenario_id": "api-session",
        "world_id": "flat-floor",
        "seed": 7,
        "timestep_s": 0.002,
        "duration_s": 2.0,
        "entities": [
            {
                "name": "robot_1",
                "entity_type": "robot",
                "spawn": {"position": [10.0, 5.0, 0.3]},
                "collision": {"kind": "sphere", "radius": 0.2},
                "visual": {"kind": "color", "color_rgba": [0.2, 0.4, 0.8, 1.0]},
            },
            {
                "name": "target_box",
                "entity_type": "static",
                "spawn": {"position": [9.0, 5.0, 0.3]},
                "collision": {"kind": "box", "box": [0.4, 0.4, 0.4]},
                "visual": {"kind": "color", "color_rgba": [1.0, 0.0, 0.0, 1.0]},
            },
        ],
    }
)


@pytest.fixture(autouse=True)
def reset_sessions():
    reset_sessions_store()
    yield
    reset_sessions_store()


async def _wait_terminal(client, sid, headers):
    r = await client.get(f"/api/v1/sessions/{sid}", headers=headers)
    for _ in range(200):
        if r.json()["status"] in ("completed", "failed"):
            break
        await asyncio.sleep(0.02)
        r = await client.get(f"/api/v1/sessions/{sid}", headers=headers)
    return r.json()


async def test_create_session_runs_to_completion(client, auth_headers):
    resp = await client.post(
        "/api/v1/sessions",
        json={"manifest_yaml": MANIFEST_YAML, "steps": 20},
        headers=auth_headers,
    )
    assert resp.status_code in (201, 202), resp.text
    sid = resp.json()["id"]

    status = await _wait_terminal(client, sid, auth_headers)
    assert status["status"] == "completed", status
    assert status["steps_done"] == 20
    assert status["scenario_id"] == "api-session"


async def test_recording_download_is_mcap(client, auth_headers):
    resp = await client.post(
        "/api/v1/sessions",
        json={"manifest_yaml": MANIFEST_YAML, "steps": 10},
        headers=auth_headers,
    )
    sid = resp.json()["id"]
    await _wait_terminal(client, sid, auth_headers)

    r = await client.get(f"/api/v1/sessions/{sid}/recording", headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.content[:8] == b"\x89MCAP0\r\n"


async def test_events_sse_streams_worldstate_frames(client, auth_headers):
    resp = await client.post(
        "/api/v1/sessions",
        json={"manifest_yaml": MANIFEST_YAML, "steps": 5},
        headers=auth_headers,
    )
    sid = resp.json()["id"]
    await _wait_terminal(client, sid, auth_headers)

    async with client.stream(
        "GET", f"/api/v1/sessions/{sid}/events", headers=auth_headers
    ) as stream:
        assert stream.status_code == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        text = "".join([chunk async for chunk in stream.aiter_text()])

    frames = [
        json.loads(line[len("data: ") :]) for line in text.splitlines() if line.startswith("data: ")
    ]
    assert len(frames) == 5
    for frame in frames:
        assert frame["schema_version"] == "worldstate-v1"
        assert frame["scenario_id"] == "api-session"


async def test_invalid_manifest_returns_400(client, auth_headers):
    resp = await client.post(
        "/api/v1/sessions",
        json={"manifest_yaml": "schema_version: bogus\n", "steps": 5},
        headers=auth_headers,
    )
    assert resp.status_code == 400


async def test_requires_auth(client):
    resp = await client.post(
        "/api/v1/sessions",
        json={"manifest_yaml": MANIFEST_YAML, "steps": 5},
    )
    assert resp.status_code == 401


async def test_other_users_session_is_404(client, auth_headers):
    resp = await client.post(
        "/api/v1/sessions",
        json={"manifest_yaml": MANIFEST_YAML, "steps": 5},
        headers=auth_headers,
    )
    sid = resp.json()["id"]
    await _wait_terminal(client, sid, auth_headers)

    await client.post(
        "/api/v1/auth/register",
        json={"email": "other@example.com", "password": "other-password-123"},
    )
    other_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "other@example.com", "password": "other-password-123"},
    )
    other_headers = {"Authorization": f"Bearer {other_login.json()['access_token']}"}

    r = await client.get(f"/api/v1/sessions/{sid}", headers=other_headers)
    assert r.status_code == 404
    r = await client.get(f"/api/v1/sessions/{sid}/recording", headers=other_headers)
    assert r.status_code == 404


async def test_session_recording_carries_gt_channels(client, auth_headers, tmp_path):
    """The API path must write the same channel set consumers rely on."""
    from mcap.reader import make_reader

    resp = await client.post(
        "/api/v1/sessions", json={"manifest_yaml": MANIFEST_YAML, "steps": 5}, headers=auth_headers
    )
    sid = resp.json()["id"]
    assert (await _wait_terminal(client, sid, auth_headers))["status"] == "completed"
    r = await client.get(f"/api/v1/sessions/{sid}/recording", headers=auth_headers)
    p = tmp_path / "s.mcap"
    p.write_bytes(r.content)
    with open(p, "rb") as fh:
        topics = {ch.topic for _s, ch, _m in make_reader(fh).iter_messages()}
    assert {
        "/roboreco/session",
        "/roboreco/world/state",
        "/roboreco/gt/robot_1",
        "/roboreco/gt/target_box",
    } <= topics


def _mesh_manifest(mesh_ref):
    data = yaml.safe_load(MANIFEST_YAML)
    data["entities"][1]["collision"] = {"kind": "mesh", "mesh_ref": mesh_ref}
    return {"manifest_yaml": yaml.safe_dump(data), "steps": 5}


async def test_mesh_files_come_from_the_asset_folder_only(
    client, auth_headers, tmp_path, monkeypatch
):
    mjcf = '<mujoco><worldbody><body name="b"><geom size="0.2"/></body></worldbody></mujoco>'
    assets = tmp_path / "assets"
    (assets / "props").mkdir(parents=True)
    (assets / "props" / "ball.xml").write_text(mjcf)
    outside = tmp_path / "secret.xml"
    outside.write_text(mjcf)
    (assets / "link.xml").symlink_to(outside)
    good = _mesh_manifest("props/ball.xml")

    monkeypatch.delenv("ASSET_DIR", raising=False)
    resp = await client.post("/api/v1/sessions", json=good, headers=auth_headers)
    assert resp.status_code == 400 and "ASSET_DIR" in resp.json()["detail"]

    monkeypatch.setenv("ASSET_DIR", str(assets))
    for ref in (str(outside), "../secret.xml", "link.xml", "props", "nope.xml", "a\0b"):
        resp = await client.post("/api/v1/sessions", json=_mesh_manifest(ref), headers=auth_headers)
        assert resp.status_code == 400, ref
        # the same answer whether or not the file exists
        assert resp.json()["detail"] == f"entity target_box: no asset {ref!r}"

    resp = await client.post("/api/v1/sessions", json=good, headers=auth_headers)
    assert resp.status_code == 201
    result = await _wait_terminal(client, resp.json()["id"], auth_headers)
    assert result["status"] == "completed", result
