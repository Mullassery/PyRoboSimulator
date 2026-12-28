"""The examples run, and what they print is right."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"


def run(name, *args):
    result = subprocess.run(
        [sys.executable, str(EXAMPLES / name), *map(str, args)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_basic_engine():
    out = run("01_basic_engine.py")
    # 10 m apart, closing at 2 m/s, touching at 1 m
    assert float(re.search(r"after ([\d.]+) s", out)[1]) == pytest.approx(4.5, abs=0.03)
    assert float(re.search(r"20 m: ([\d.]+) m", out)[1]) == pytest.approx(15.1, abs=0.1)


def test_sensor_simulation():
    pytest.importorskip("mujoco")
    out = run("02_sensor_simulation.py")
    assert "LiDAR: 3.00 m ahead" in out
    assert "Depth image (48, 64): 3.00 m ahead" in out
    assert re.search(r"IMU at rest: \[\s*-?0\.\s+-?0\.\s+9\.81\]", out), out


def test_ai_training(tmp_path):
    for package in ("gymnasium", "pettingzoo", "PIL"):
        pytest.importorskip(package)
    import numpy as np

    run("03_ai_training.py", tmp_path / "t.npz")
    data = np.load(tmp_path / "t.npz")
    assert len(data["reward"]) > 0
    assert np.isfinite(data["observation"]).all()
    assert (data["observation"] != data["next_observation"]).any()
