"""Tests for libraries.manifest: roboreco-manifest-v1 schema and loader."""

import hashlib
import json

import pytest

from src.models.manifest import SCHEMA_VERSION, ScenarioManifest


def _minimal_dict() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "scenario_id": "urban_pothole_run",
        "world_id": "world-001",
        "seed": 42,
        "timestep_s": 0.002,
        "duration_s": 10.0,
        "geo_origin": {"lat": 12.9716, "lon": 77.5946, "altitude": 920.0},
        "entities": [
            {
                "name": "robot_1",
                "entity_type": "robot",
                "spawn": {"position": [10.0, 5.0, 0.0], "quaternion_xyzw": [0.0, 0.0, 0.0, 1.0]},
                "collision": {"kind": "sphere", "radius": 0.3},
                "visual": {"kind": "color", "color_rgba": [0.2, 0.4, 0.8, 1.0]},
            },
            {
                "name": "pothole_a",
                "entity_type": "static",
                "spawn": {"position": [12.0, 5.0, 0.0], "quaternion_xyzw": [0.0, 0.0, 0.0, 1.0]},
                "collision": {"kind": "box", "box": [0.4, 0.4, 0.1]},
                "visual": {"kind": "color", "color_rgba": [0.1, 0.1, 0.1, 1.0]},
            },
        ],
        "environment": {"weather": "clear", "time_of_day": "noon"},
        "provenance": {"label": "reference scenario"},
    }


def test_minimal_manifest_round_trip():
    m = ScenarioManifest.model_validate(_minimal_dict())
    assert m.schema_version == SCHEMA_VERSION
    assert m.scenario_id == "urban_pothole_run"
    assert m.seed == 42
    assert m.entities[0].name == "robot_1"
    assert m.entities[0].collision.radius == 0.3
    d = m.to_dict()
    assert ScenarioManifest.model_validate(d).seed == 42


def test_from_yaml_and_from_dict_match(tmp_path):
    import yaml

    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(_minimal_dict()))
    a = ScenarioManifest.from_yaml(path)
    b = ScenarioManifest.from_dict(_minimal_dict())
    assert a == b


def test_wrong_schema_version_rejected():
    d = _minimal_dict()
    d["schema_version"] = "legacy-spec"
    with pytest.raises(Exception):
        ScenarioManifest.model_validate(d)


def test_bad_entity_type_rejected():
    d = _minimal_dict()
    d["entities"][0]["entity_type"] = "spaceship"
    with pytest.raises(Exception):
        ScenarioManifest.model_validate(d)


@pytest.mark.parametrize(
    "where, field",
    [
        (lambda d: d["geo_origin"], "alt"),
        (lambda d: d, "timestep"),
        (lambda d: d["entities"][0], "velocity"),
        (lambda d: d["entities"][0]["spawn"], "rotation"),
        (lambda d: d["entities"][0]["collision"], "size"),
    ],
)
def test_misspelled_field_is_refused_by_name(where, field):
    d = _minimal_dict()
    where(d)[field] = 1.0
    with pytest.raises(ValueError, match=rf"\b{field}\n  Extra inputs are not permitted"):
        ScenarioManifest.model_validate(d)


def test_non_seeded_values_rejected():
    d = _minimal_dict()
    d["seed"] = -1
    with pytest.raises(Exception):
        ScenarioManifest.model_validate(d)
    d2 = _minimal_dict()
    d2["timestep_s"] = 0
    with pytest.raises(Exception):
        ScenarioManifest.model_validate(d2)


def test_manifest_hash_stable_and_sensitive():
    a = ScenarioManifest.model_validate(_minimal_dict())
    b = ScenarioManifest.model_validate(_minimal_dict())
    assert a.canonical_hash() == b.canonical_hash()
    d = _minimal_dict()
    d["seed"] = 43
    assert a.canonical_hash() != ScenarioManifest.model_validate(d).canonical_hash()
    # hash is sha256 over sorted-key canonical json
    assert (
        a.canonical_hash()
        == hashlib.sha256(
            json.dumps(a.to_dict(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )


def test_json_schema_mirror_is_current():
    from pathlib import Path

    schema = ScenarioManifest.model_json_schema()
    schema["$id"] = "https://mullassery.github.io/roboreco/schemas/manifest-v1"
    schema["title"] = "roboreco-manifest-v1"
    committed = Path("src/schemas/roboreco/manifest-v1.schema.json")
    assert committed.exists(), "manifest-v1.schema.json mirror missing"
    assert json.loads(committed.read_text()) == schema
