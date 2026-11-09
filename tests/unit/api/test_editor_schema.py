"""Configuration editor contracts preserve inputs and canonical metadata."""

import json

import pytest

import ALB
from ALB.api._config_fields import BEARING_FIELD_GROUPS, SIMULATION_FIELD_GROUPS


@pytest.mark.parametrize("kind,groups", [
    ("bearing", BEARING_FIELD_GROUPS), ("simulation", SIMULATION_FIELD_GROUPS),
])
def test_schema_covers_source_and_is_independent(kind, groups):
    schema = ALB.get_configuration_schema(kind)
    json.dumps(schema)
    assert set(schema["groups"]) == set(groups)
    for group, fields in groups.items():
        assert set(schema["groups"][group]) == set(fields)
        for key, field in fields.items():
            assert schema["groups"][group][key]["has_default"] == field.has_default
    schema["groups"].clear()
    assert ALB.get_configuration_schema(kind)["groups"]


def test_read_preserves_requested_simulation_and_does_not_build(tmp_path, monkeypatch):
    from ALB.dynamics import rotor

    def reject(*args, **kwargs):
        pytest.fail("document read must not construct a rotor")

    monkeypatch.setattr(rotor.RossRotor, "__init__", reject)
    profile = tmp_path / "profile.json5"
    profile.write_text(json.dumps({
        "schema_version": "0.4.0", "kind": "simulation_profile",
        "spec": {"time_grid": {"time_step": 0.0003, "steps": 13}},
    }), encoding="utf-8")
    source = tmp_path / "测试.json5"
    source.write_text(json.dumps({
        "schema_version": "0.4.0", "kind": "simulation", "includes": [profile.name],
        "spec": {"rotor": {"model": "ross_excel", "file": "not-yet-imported.xlsx"}},
    }), encoding="utf-8")
    result = ALB.read_configuration_document(source)
    assert result["spec"]["time_grid"] == {"time_step": 0.0003, "steps": 13}
    assert result["source"] == str(source.resolve())
    assert result["resource_root"] == str(tmp_path.resolve())


def test_document_rejects_escaping_include(tmp_path):
    source = tmp_path / "bearing.json5"
    source.write_text(json.dumps({
        "schema_version": "0.4.0", "kind": "bearing",
        "includes": ["../outside.json5"], "spec": {},
    }), encoding="utf-8")
    with pytest.raises(ALB.ConfigurationError, match="escapes"):
        ALB.read_configuration_document(source)


def test_schema_rejects_unknown_kind():
    with pytest.raises(ALB.ConfigurationError):
        ALB.get_configuration_schema("unknown")
