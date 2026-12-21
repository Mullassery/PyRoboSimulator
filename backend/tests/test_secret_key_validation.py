"""Settings must refuse placeholder SECRET_KEY values, including the k8s one."""

from pathlib import Path

import pytest

from src.config.settings import Settings

K8S = Path(__file__).resolve().parents[1] / "k8s" / "deployment.yaml"


@pytest.mark.parametrize(
    "key",
    [
        "",
        "   ",
        "change-me-in-production",
        "your-super-secret-key-change-in-production",
        "your-secret-key-here",
        "Your-Secret-Key",
        "prod-key-CHANGE-ME-please",
    ],
)
def test_placeholder_keys_are_refused(key):
    with pytest.raises(ValueError, match="SECRET_KEY"):
        Settings(SECRET_KEY=key, _env_file=None)


def test_a_random_key_is_accepted():
    assert Settings(SECRET_KEY="k3Jq9vX2mR7tW1yZ8pL4nB6cD0fG5hS", _env_file=None)


def test_the_k8s_manifest_ships_no_usable_key():
    line = next(l for l in K8S.read_text().splitlines() if l.strip().startswith("SECRET_KEY:"))
    value = line.split(":", 1)[1].strip().strip('"')
    with pytest.raises(ValueError, match="SECRET_KEY"):
        Settings(SECRET_KEY=value, _env_file=None)
