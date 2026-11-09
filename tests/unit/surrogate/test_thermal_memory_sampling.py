"""Contracts for physically timed, restartable thermal-memory sampling."""

import dataclasses
import json
import time
from types import SimpleNamespace

import numpy as np
import pytest

from ALB.surrogate.training import thermal_memory_sampling as sampling


@pytest.fixture
def raw():
    return {"miu": .0195, "c": .00012, "r": .04, "l": .06, "ps": 7e6,
            "rho": 872., "lx": 80., "lz": 2., "nx": 59, "nz": 39,
            "bias": 45., "freq": 50., "coe": False, "reynold": True,
            "iter_method": "newton", "error_set": 1e-6, "max_iter": 60,
            "damp": .8, "xrange": [.49, .51], "zrange": [.2, .8], "h_tank": 2.,
            "thermal": {"t_in": 20., "beta": .03, "k_lub": .13,
                        "cp_lub": 2000., "heat_partition": .9, "tol": 1e-6,
                        "relax": .5, "max_iter": 60, "miu_min": .0001,
                        "miu_max": 1., "max_delta_t": 80., "supg": True,
                        "flow_rate_factor": 1., "pressure_backend": "skfem"}}


def test_source_family_and_strict_configuration(raw):
    constants = sampling.physical_constants(raw)
    assert constants["force_scale"] == 8400.
    assert constants["lambda_per_hz"] == pytest.approx(.006563684651250103)
    assert constants["cq0"] == pytest.approx(1.3457122291523556)
    config = sampling.build_physical_config(raw, 80., .0002)
    assert config.spec["time_step"] == .0002
    assert config.spec["film"]["rotation_frequency_hz"] == 80.
    assert config.spec["thermal"]["transient_enabled"] is True
    assert config.spec["thermal"]["k_lub"] == .13
    assert config.control_mode == "external_spool"
    assert config.spec["valve"]["model"] == "static"
    changed = {**raw, "thermal": {**raw["thermal"], "k_lub": 0.}}
    with pytest.raises(ValueError, match="k_lub"):
        sampling.physical_constants(changed)


def test_design_is_deterministic_and_all_splits_cover_frequency(raw):
    constants = sampling.physical_constants(raw)
    specs = sampling.design_trajectories(20260923, 192, constants)
    assert specs == sampling.design_trajectories(20260923, 192, constants)
    assert sum(s.kind == "smooth" for s in specs) == 64
    coverage = sampling.design_coverage(specs, constants)
    assert .849 < coverage["e_norm_max"] < .85
    assert .399 < coverage["v_norm_max"] < .4
    assert coverage["spool_min"] == [-.6, -.6]
    assert coverage["spool_max"] == [.6, .6]
    for split, count in (("train", 144), ("validation", 24), ("test", 24)):
        subset = [s for s in specs if s.split == split]
        assert len(subset) == count
        assert {min(7, int((s.spin_frequency_hz - 1) / 199 * 8)) for s in subset} == set(range(8))
    for spec in specs:
        arrays = sampling.trajectory_arrays(spec, constants)
        assert arrays["x"].shape == (257, 12)
        sampling.validate_envelope(arrays["x"])
        assert spec.excitation_frequency_hz / spec.spin_frequency_hz in (.25, .5, 1., 2.)
        np.testing.assert_allclose(arrays["x"][0, 2:4], 0., atol=0)


@pytest.mark.parametrize("kind", ["periodic", "smooth"])
def test_analytic_velocity_and_refinement_use_seconds(raw, kind):
    constants = sampling.physical_constants(raw)
    spec = next(s for s in sampling.design_trajectories(20, 10, constants) if s.kind == kind)
    dense = dataclasses.replace(spec, points_per_cycle=4096)
    arrays = sampling.trajectory_arrays(dense, constants)
    numerical = np.gradient(arrays["x"][:, :2], arrays["time_s"], axis=0, edge_order=2)
    expected = arrays["x"][:, 2:4] * 2 * np.pi * dense.spin_frequency_hz
    np.testing.assert_allclose(numerical[1:-1], expected[1:-1], atol=2e-5, rtol=2e-5)
    coarse = sampling.trajectory_arrays(spec, constants)
    fine = sampling.trajectory_arrays(dataclasses.replace(spec, points_per_cycle=128), constants)
    np.testing.assert_allclose(coarse["time_s"], fine["time_s"][::2], atol=0, rtol=0)
    np.testing.assert_allclose(coarse["x"], fine["x"][::2], atol=0, rtol=0)


def test_paired_histories_share_current_input_and_groups(raw):
    constants = sampling.physical_constants(raw)
    specs, manifests = sampling.make_audits(42, constants)
    lookup = {s.trajectory_id: s for s in specs}
    assert len(manifests["paired_history"]["cases"]) == 12
    for pair in manifests["paired_history"]["cases"]:
        a, b = lookup[pair["first_id"]], lookup[pair["second_id"]]
        assert a.group_id == b.group_id
        assert a.split == b.split == "audit"
        xa = sampling.trajectory_arrays(a, constants)["x"]
        xb = sampling.trajectory_arrays(b, constants)["x"]
        midpoint = (len(xa) - 1) // 2
        assert not np.allclose(xa[:midpoint], xb[:midpoint])
        np.testing.assert_allclose(xa[midpoint:], xb[midpoint:], atol=1e-12)
    for case in manifests["kc"]["cases"]:
        a, b = lookup[case["positive_id"]], lookup[case["negative_id"]]
        assert a.parameters["direction"] == -b.parameters["direction"]
        assert a.cycles == 4
        assert case["discard_cycles"] == 3


def test_signed_edotv_and_spool_component_envelope(raw):
    constants = sampling.physical_constants(raw)
    spec = sampling.design_trajectories(7, 1, constants)[0]
    x = sampling.trajectory_arrays(spec, constants)["x"][:1].copy()
    x[0, :6] = [.8, 0., -.39, 0., .6, .6]
    sampling.validate_envelope(x)
    x[0, 2] = .39
    with pytest.raises(ValueError, match="signed"):
        sampling.validate_envelope(x)


def _mock_solver(monkeypatch, *, fail_at=None):
    import ALB
    calls = []
    def calculate(**kwargs):
        index = len(calls)
        calls.append(kwargs)
        if index == fail_at:
            raise RuntimeError("controlled physical failure")
        return SimpleNamespace(force=np.array([8400., 4200.]),
                               convergence=SimpleNamespace(converged=True), index=index)
    monkeypatch.setattr(ALB, "build_bearing", lambda config: SimpleNamespace(calculate=calculate))
    monkeypatch.setattr(sampling, "_diagnostics", lambda bearing, result, scale: {
        "pad_transient": np.full(4, result.index > 0),
        "pad_temperature_c": np.full(4, 20. + result.index),
    })
    return calls


def test_completed_atomic_trajectory_and_resume_identity(raw, tmp_path, monkeypatch):
    calls = _mock_solver(monkeypatch)
    spec = sampling.TrajectorySpec("a", "a", "train", "periodic", 50., 25., 2, 1,
                                   {"center": [.2, .2], "amplitudes": [.001, .001]})
    record = sampling.sample_trajectory(spec, raw, tmp_path, "source", time.time() + 60)
    assert record["complete"]
    assert record["build_seconds"] > 0
    assert record["steady_initialization_seconds"] > 0
    assert record["transient_steps"] == 2
    assert len(calls) == 3
    assert [c["time"] for c in calls] == [0., .02, .04]
    np.testing.assert_allclose(calls[0]["velocity"], [0., 0.])
    np.testing.assert_allclose(calls[-1]["velocity"], [0., .00012 * .001 * 2 * np.pi * 25], atol=1e-18)
    with np.load(tmp_path / "trajectories/a.npz", allow_pickle=False) as arrays:
        assert arrays["force_nondim"].shape == (3, 2)
        np.testing.assert_array_equal(arrays["sample_converged"], [True, True, True])
        np.testing.assert_array_equal(arrays["pad_transient"][:, 0], [False, True, True])
        assert arrays["calculate_seconds"].shape == (3,)
        assert record["steady_initialization_seconds"] == arrays["calculate_seconds"][0]
        assert record["transient_seconds"] == sum(arrays["calculate_seconds"][1:])
        assert record["p75_step_seconds"] == np.quantile(arrays["calculate_seconds"][1:], .75)
    timings = sampling._phase_timings([record], [{"elapsed_s": 2.5}], tmp_path)
    assert timings["transient_steps"] == 2
    assert timings["p75_step_seconds"] == record["p75_step_seconds"]
    assert timings["failure_elapsed_s"] == 2.5
    sampling.sample_trajectory(spec, raw, tmp_path, "source", time.time() + 60)
    assert len(calls) == 3  # The entire committed trajectory is skipped.
    with pytest.raises(ValueError, match="changed"):
        sampling.complete_record(tmp_path, spec, "different_source")
    path = tmp_path / "trajectories/a.npz"
    path.write_bytes(path.read_bytes() + b"corruption")
    with pytest.raises(ValueError, match="digest"):
        sampling.complete_record(tmp_path, spec, "source")


def test_failed_step_never_commits_partial_trajectory(raw, tmp_path, monkeypatch):
    calls = _mock_solver(monkeypatch, fail_at=1)
    spec = sampling.TrajectorySpec("bad", "bad", "train", "periodic", 50., 25., 2, 1,
                                   {"center": [.2, .2], "amplitudes": [.001, .001]})
    with pytest.raises(RuntimeError, match="controlled"):
        sampling.sample_trajectory(spec, raw, tmp_path, "source", time.time() + 60)
    assert len(calls) == 2
    assert not (tmp_path / "trajectories/bad.json").exists()
    assert not (tmp_path / "trajectories/bad.npz").exists()
    assert json.loads((tmp_path / "progress/bad.json").read_text())["complete"] is False


def test_worker_failure_retains_measured_cost(raw, tmp_path, monkeypatch):
    _mock_solver(monkeypatch, fail_at=1)
    spec = sampling.TrajectorySpec("bad", "bad", "train", "periodic", 50., 25., 2, 1,
                                   {"center": [.2, .2], "amplitudes": [.001, .001]})
    messages = []
    sampling._worker(spec, raw, str(tmp_path), "source", time.time() + 60,
                     SimpleNamespace(put=messages.append))
    failure = json.loads((tmp_path / "failures/bad.json").read_text(encoding="utf-8"))
    assert failure["elapsed_s"] > 0
    assert messages[0]["elapsed_s"] == failure["elapsed_s"]
    assert messages[0]["ok"] is False


@pytest.mark.parametrize("overrides", [{"workers": 33}, {"workers": 1.5},
                                      {"total_hours": 37}, {"force_resolution_tolerance": .006},
                                      {"budgets_hours": {"pilot": 4, "production": 27}}])
def test_config_rejects_resource_and_accuracy_relaxations(raw, tmp_path, overrides):
    config = {"run_id": "test", "physical_source": raw, **overrides}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError):
        sampling.load_config(path)


def test_restart_does_not_extend_absolute_deadline(raw, tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"run_id": "test", "physical_source": raw}), encoding="utf-8")
    config = sampling.load_config(path)
    monkeypatch.setattr(sampling, "configure_resources", lambda *a: None)
    deadlines = []
    def fake_phase(specs, raw, root, source_hash, workers, deadline, phase, absolute):
        deadlines.append(absolute)
        return {"completed": 1}
    monkeypatch.setattr(sampling, "run_phase", fake_phase)
    output = tmp_path / "output"
    sampling.run_pipeline(config, output, smoke=True)
    sampling.run_pipeline(config, output, smoke=True)
    assert deadlines[0] == deadlines[1]
    assert json.loads((output / "sampling_summary.json").read_text())["data_ready"] is False


def test_expired_phase_does_not_launch_or_claim_samples(raw, tmp_path):
    constants = sampling.physical_constants(raw)
    specs = sampling.design_trajectories(99, 1, constants)
    result = sampling.run_phase(specs, raw, tmp_path, "source", 1,
                                time.time() - 1, "pilot", time.time() - 1)
    assert result["completed"] == 0
    assert result["budget_exhausted"] is True
    assert not (tmp_path / "trajectories").exists()


def test_measured_decay_time_and_adaptive_history_duration(raw, tmp_path):
    root = tmp_path / "trajectories"
    root.mkdir()
    t = np.linspace(0, 4, 401)
    gap = np.exp(-np.maximum(t - 2, 0) / .4)
    for sid, multiplier in (("a", 1.), ("b", 0.)):
        np.savez(root / (sid + ".npz"), time_s=t,
                 pad_temperature_c=20 + multiplier * gap[:, None] * np.ones((1, 4)),
                 force_nondim=multiplier * gap[:, None] * np.ones((1, 2)))
        (root / (sid + ".json")).write_text("{}")
    manifests = {"paired_history": {"cases": [{"case_id": "pair", "first_id": "a", "second_id": "b",
                                               "shared_start_fraction": .5}]}}
    report = sampling.estimate_time_scales(tmp_path, manifests)
    assert report["effective_time_scale_s"] == pytest.approx(.4)
    assert report["thermal_memory_tau_bounds_s"] == pytest.approx([.04, 4.])
    specs = sampling.design_trajectories(99, 4, sampling.physical_constants(raw))
    adapted = sampling.adapt_history_horizons(specs, .4)
    assert all(4 <= s.cycles <= 16 for s in adapted)
    assert any(not s.parameters["history_target_met"] for s in adapted)


def test_extended_resolution_does_not_erase_fixed_pair_failure(tmp_path):
    root = tmp_path / "trajectories"
    root.mkdir()
    for ppc, value in ((64, 2.), (128, 2.), (256, 1.), (512, 1.)):
        arrays = {"time_s": np.linspace(0, 1, ppc + 1), "force_nondim": np.full((ppc + 1, 2), value)}
        for key in ("pad_force_nondim", "pad_temperature_c", "hole_pressure_pa", "hole_flow_m3_s",
                    "pad_net_flow_m3_s", "pad_inlet_flow_m3_s"):
            arrays[key] = np.ones((ppc + 1, 2))
        np.savez(root / f"p{ppc}.npz", **arrays)
        (root / f"p{ppc}.json").write_text("{}")
    fixed = {"timestep": {"cases": [{"case_id": "fixed", "low_id": "p64", "coarse_id": "p128", "fine_id": "p256"}]},
             "paired_history": {"cases": []}, "kc": {"cases": []}}
    extended = {**fixed, "timestep": {"cases": [{"case_id": "extended", "low_id": "p128", "coarse_id": "p256", "fine_id": "p512"}]}}
    assert sampling.audit_results(tmp_path, fixed, .005)["resolution_passed"] is False
    assert sampling.audit_results(tmp_path, extended, .005)["resolution_passed"] is True
    assert fixed["timestep"]["cases"][0]["coarse_id"] == "p128"


def test_persistent_progress_lock_does_not_discard_completed_physics(raw, tmp_path, monkeypatch):
    calls = _mock_solver(monkeypatch)
    publish = sampling.atomic_json

    def locked_progress(path, payload):
        if path.parent.name == "progress":
            raise PermissionError("Persistent progress reader lock")
        return publish(path, payload)

    monkeypatch.setattr(sampling, "atomic_json", locked_progress)
    spec = sampling.TrajectorySpec("locked", "locked", "train", "periodic", 50., 25., 2, 1,
                                   {"center": [.2, .2], "amplitudes": [.001, .001]})
    with pytest.warns(RuntimeWarning):
        record = sampling.sample_trajectory(spec, raw, tmp_path, "source", time.time() + 60)
    assert len(calls) == 3
    assert [call["time"] for call in calls] == [0., .02, .04]
    assert record["complete"] is True
    assert record["n_samples"] == 3
    assert sampling.complete_record(tmp_path, spec, "source")["complete"] is True
    with np.load(tmp_path / "trajectories/locked.npz", allow_pickle=False) as arrays:
        np.testing.assert_array_equal(arrays["force_nondim"], np.tile([1., .5], (3, 1)))
        np.testing.assert_array_equal(arrays["sample_converged"], [True, True, True])
        np.testing.assert_array_equal(arrays["pad_transient"][:, 0], [False, True, True])


def test_persistent_commit_lock_still_rejects_uncommitted_trajectory(raw, tmp_path, monkeypatch):
    calls = _mock_solver(monkeypatch)
    publish = sampling.atomic_json

    def locked_commit(path, payload):
        if path.parent.name == "trajectories":
            raise PermissionError("Persistent final commit reader lock")
        return publish(path, payload)

    monkeypatch.setattr(sampling, "atomic_json", locked_commit)
    spec = sampling.TrajectorySpec("locked", "locked", "train", "periodic", 50., 25., 2, 1,
                                   {"center": [.2, .2], "amplitudes": [.001, .001]})
    with pytest.raises(PermissionError, match="final commit"):
        sampling.sample_trajectory(spec, raw, tmp_path, "source", time.time() + 60)
    assert len(calls) == 3
    assert (tmp_path / "trajectories/locked.npz").exists()
    assert not (tmp_path / "trajectories/locked.json").exists()
    assert sampling.complete_record(tmp_path, spec, "source") is None
