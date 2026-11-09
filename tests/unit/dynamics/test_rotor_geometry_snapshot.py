"""Native geometry provenance and side-effect-free engineering previews."""

import json

import numpy as np
import pandas as pd
import pytest
import ross as rs

from ALB.dynamics.rotor import RossRotor
import ALB.dynamics.rotor as rotor_module


def test_geometry_snapshot_copies_real_ross_geometry_without_advancing(monkeypatch):
    model = rs.rotor_example()
    rotor = RossRotor(model, speed=20., dt=1e-3)
    state_before = rotor.current_state().copy()
    rotor.input_force(0., np.zeros(model.ndof))
    lifecycle_before = rotor.lifecycle_state

    def no_rebuild(*args, **kwargs):
        raise AssertionError("geometry reads must not rebuild the numerical model")

    monkeypatch.setattr(model, "_lti", no_rebuild)
    snapshot = rotor.geometry_snapshot()
    assert snapshot["nodes"] == list(model.nodes)
    assert snapshot["axial_positions"] == list(model.nodes_pos)
    assert snapshot["shaft_elements"][0] == {
        "n_l": 0, "n_r": 1, "L": 0.25, "idl": 0., "odl": 0.05,
        "idr": 0., "odr": 0.05,
    }
    assert snapshot["disk_elements"][0]["m"] == model.disk_elements[0].m
    assert snapshot["disk_elements"][0]["Ip"] == model.disk_elements[0].Ip
    assert snapshot["bearing_nodes"] == [0, 6]
    assert snapshot["units"]["length"] == "m"
    json.dumps(snapshot, allow_nan=False)
    snapshot["axial_positions"][0] = 99.
    snapshot["shaft_elements"][0]["L"] = 99.
    snapshot["disk_elements"][0]["m"] = 99.
    assert rotor.geometry_snapshot()["axial_positions"][0] == 0.
    assert model.shaft_elements[0].L == 0.25
    assert model.disk_elements[0].m != 99.
    np.testing.assert_array_equal(rotor._xk0, state_before)
    assert rotor.lifecycle_state == lifecycle_before
    with pytest.raises(RuntimeError, match="unavailable"):
        rotor.current_state()


def test_geometry_snapshot_rejects_missing_positions_without_inventing_lengths(monkeypatch):
    model = rs.rotor_example()
    rotor = RossRotor(model, speed=20., dt=1e-3)
    monkeypatch.setattr(model, "nodes_pos", [])
    with pytest.raises(ValueError, match="physical node positions"):
        rotor.geometry_snapshot()


def test_excel_rotor_factory_does_not_persist_materials(monkeypatch, tmp_path):
    element_data = np.zeros((35, 7), dtype=float)
    element_data[:, 4] = 10.
    element_data[:, 6] = 80.
    monkeypatch.setattr(rotor_module.pd, "read_excel",
                        lambda *args, **kwargs: pd.DataFrame(element_data))

    def forbid_material_write(*args, **kwargs):
        raise AssertionError("reading an engineering rotor must not write a material file")

    monkeypatch.setattr(rotor_module.rs.Material, "save_material", forbid_material_write)
    monkeypatch.setattr(rotor_module, "RossRotor", lambda rotor, speed, dt: rotor)
    monkeypatch.chdir(tmp_path)
    model = rotor_module.rotor0(dt=1e-3, freq=50., rotor_path="input.xlsx")
    assert len(model.shaft_elements) == 35
    np.testing.assert_allclose(model.nodes_pos, np.arange(36) * 0.01, rtol=0., atol=1e-15)
    assert model.disk_elements[0].n == 23
    assert list(tmp_path.iterdir()) == []
