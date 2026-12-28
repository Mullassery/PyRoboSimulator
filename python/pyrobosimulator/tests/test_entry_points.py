"""The command line, the optional parts, and the request sent to Claude."""

import json
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

from pyrobosimulator import cli


def run_cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["pyrobosimulator", *args])
    cli.main()


@pytest.mark.parametrize("args", [["dashboard"], ["dashboard", "--static"]])
def test_dashboard_shows_facts(monkeypatch, capsys, args):
    run_cli(monkeypatch, *args)
    out = capsys.readouterr().out
    assert "Rust core" in out and "working" in out
    assert "sample" not in out


def test_dashboard_export(monkeypatch, tmp_path):
    run_cli(monkeypatch, "dashboard", "--export", str(tmp_path / "x.json"))
    data = json.loads((tmp_path / "x.json").read_text())
    assert data["metrics"]["Rust core"] == "working"
    assert data["alerts"] == []


def test_no_command_prints_help(monkeypatch, capsys):
    run_cli(monkeypatch)
    assert "dashboard" in capsys.readouterr().out


@pytest.mark.parametrize(
    "module, blocked, extra",
    [
        ("pyrobosimulator.schemas", "pydantic", "worldgen"),
        ("pyrobosimulator.world_gen", "anthropic", "worldgen"),
        ("pyrobosimulator.api", "fastapi", "api"),
        ("pyrobosimulator.demo", "requests", "api"),
        ("pyrobosimulator.__main__", "uvicorn", "api"),
    ],
)
def test_missing_packages_name_the_extra(module, blocked, extra):
    code = f"import sys; sys.modules[{blocked!r}] = None; import {module}"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 1
    assert f"pip install 'pyrobosimulator[{extra}]'" in result.stderr


class FakeStream:
    def __init__(self, text, stop_reason="end_turn"):
        content = [NS(type="thinking", thinking=""), NS(type="text", text=text)]
        self.response = NS(stop_reason=stop_reason, content=content)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def get_final_message(self):
        return self.response


@pytest.fixture
def generator():
    pytest.importorskip("anthropic")
    from pyrobosimulator.world_gen import WorldGenerator

    generator = WorldGenerator(api_key="x")
    generator.sent = []

    def answer(text, stop_reason="end_turn"):
        def stream(**kwargs):
            generator.sent.append(kwargs)
            return FakeStream(text, stop_reason)

        generator.client = NS(messages=NS(stream=stream))

    generator.answer = answer
    return generator


def test_world_generation_request(generator):
    generator.answer('{"metadata": {"name": "yard"}}')
    assert generator.generate("a yard").metadata["name"] == "yard"
    sent = generator.sent[0]
    assert sent["model"] == "claude-sonnet-5-6"
    assert sent["output_config"] == {"effort": "high"}
    assert "thinking" not in sent  # a thinking budget is an error on this model


@pytest.mark.parametrize("reason", ["refusal", "max_tokens"])
def test_unfinished_world_is_an_error(generator, reason):
    generator.answer('{"metadata": {}}', reason)
    with pytest.raises(ValueError, match=reason):
        generator.generate("a yard")


def test_world_id_cannot_leave_the_output_folder(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from pyrobosimulator.api import create_app

    monkeypatch.setenv("PYROBO_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    client = TestClient(create_app())
    for world_id in ("../../evil", str(tmp_path / "evil"), "..", "a/b", ""):
        response = client.post("/api/v1/load-world", json={"spec": {}, "world_id": world_id})
        assert response.status_code == 422, world_id
    assert client.post("/api/v1/load-world", json={"spec": {}}).status_code == 200
    assert not list(tmp_path.glob("**/evil*"))

    body = {"prompt": "x", "reference_world_id": "missing"}
    assert client.post("/api/v1/generate-world", json=body).status_code == 404
