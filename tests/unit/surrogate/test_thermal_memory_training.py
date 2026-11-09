"""Data leakage, physical-time loss, KC identity and resumable training tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("sklearn")

from ALB.surrogate.inference import ALBNN_BASE_INPUT_COLS, Net, SelectiveMinMaxScaler
from ALB.surrogate.thermal_memory import FIXED_PARAMETERS, LAMBDA_PER_HZ, ThermalMemoryMLP
from ALB.surrogate.training import thermal_memory_training as training
from ALB.surrogate.training.thermal_memory_training import (
    DatasetGateError, Trajectory, fit_thermal_memory, identify_trajectory_kc,
    load_trajectories, regression_metrics, trajectory_time_mse,
)


def _trajectory(identifier: str, split: str = "train", length: int = 9) -> Trajectory:
    time = np.linspace(0, 0.08, length)
    x = np.tile([.2, .1, .01, -.01, .1, -.1, 50 * LAMBDA_PER_HZ, *FIXED_PARAMETERS], (length, 1))
    x[:, 0] += 0.02 * np.sin(time * 20)
    force = np.column_stack((1 + np.sin(time * 20), .5 + np.cos(time * 20)))
    meta = {"trajectory_id": identifier, "group_id": identifier, "base_id": identifier,
            "split": split, "complete": True, "converged": True, "spin_frequency_hz": 50.,
            "initialization": "steady_first_input", "physical_source_hash": "frozen-physical-config",
            "n_samples": length}
    return Trajectory(identifier, split, identifier, time, x, force, meta)


def _save(root: Path, trajectory: Trajectory) -> None:
    folder = root / "trajectories"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{trajectory.trajectory_id}.npz"
    np.savez(target, time_s=trajectory.time_s, x=trajectory.x, force_nondim=trajectory.force)
    meta = {**trajectory.metadata, "file_sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
    target.with_suffix(".json").write_text(json.dumps(meta), encoding="utf-8")
    (root / "manifest.json").write_text('{"schema":"test-trajectories.v1"}', encoding="utf-8")


def test_gates_reject_history_group_leakage_and_corrupt_label_hash(tmp_path):
    one, two = _trajectory("train"), _trajectory("test", "test")
    _save(tmp_path, one)
    two.metadata["group_id"] = one.group_id
    _save(tmp_path, two)
    with pytest.raises(DatasetGateError, match="group leakage"):
        load_trajectories(tmp_path, require_splits=False)
    two.metadata["group_id"] = two.group_id
    two.x[:, 0] += .01
    _save(tmp_path, two)
    path = tmp_path / "trajectories" / "test.npz"
    path.write_bytes(path.read_bytes() + b"unexpected mutation")
    with pytest.raises(DatasetGateError, match="hash mismatch"):
        load_trajectories(tmp_path, require_splits=False)


def test_gates_reject_duplicate_trajectories_even_with_distinct_group_ids(tmp_path):
    _save(tmp_path, _trajectory("one"))
    _save(tmp_path, _trajectory("two", "test"))
    with pytest.raises(DatasetGateError, match="exact trajectory leakage"):
        load_trajectories(tmp_path, require_splits=False)


@pytest.mark.parametrize("column,value", [(0, .9), (2, .5), (4, .61)])
def test_gates_reject_out_of_domain_inputs(tmp_path, column, value):
    trajectory = _trajectory("bad")
    trajectory.x[3, column] = value
    _save(tmp_path, trajectory)
    with pytest.raises(DatasetGateError, match="outside M35"):
        load_trajectories(tmp_path, require_splits=False)


def test_complete_records_require_convergence_and_monotonic_seconds(tmp_path):
    trajectory = _trajectory("bad")
    trajectory.time_s[4] = trajectory.time_s[3]
    _save(tmp_path, trajectory)
    with pytest.raises(DatasetGateError, match="increase strictly"):
        load_trajectories(tmp_path, require_splits=False)
    trajectory.metadata["converged"] = False
    _save(tmp_path, trajectory)
    records, summary = load_trajectories(tmp_path, require_splits=False)
    assert records == []
    assert summary["excluded"] == [{"trajectory_id": "bad", "reason": "not_converged"}]


@pytest.mark.parametrize("key,value,message", [
    ("sample_converged", np.array([True] * 8 + [False]), "unconverged sample"),
    ("pad_temperature_c", np.array([20.] * 8 + [np.nan]), "nonfinite array"),
])
def test_gate_rejects_false_convergence_claim_or_nonfinite_diagnostics(tmp_path, key, value, message):
    trajectory = _trajectory("bad")
    _save(tmp_path, trajectory)
    target = tmp_path / "trajectories" / "bad.npz"
    with np.load(target) as archive:
        arrays = {name: archive[name] for name in archive.files}
    arrays[key] = value
    np.savez(target, **arrays)
    sidecar = target.with_suffix(".json")
    metadata = json.loads(sidecar.read_text("utf-8"))
    metadata["file_sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
    sidecar.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(DatasetGateError, match=message):
        load_trajectories(tmp_path, require_splits=False)


def test_loss_equal_trajectory_weighting_and_chunk_additivity():
    # First trajectory contributes 1, second contributes 9, regardless of its
    # duration or number of valid steps. Padded force errors have zero weight.
    prediction = torch.tensor([[[0., 0.], [2., 4.], [999., 999.]],
                               [[0., 0.], [6., 12.], [6., 12.]]], requires_grad=True)
    target = torch.zeros_like(prediction)
    dt = torch.tensor([[0., 1., 0.], [0., 2., 3.]])
    output_range = torch.tensor([2., 4.])
    loss = trajectory_time_mse(prediction, target, dt, output_range)
    assert float(loss.detach()) == pytest.approx(5.)
    first = trajectory_time_mse(prediction[:, :2], target[:, :2], dt[:, :2], output_range,
                                full_duration_s=dt.sum(1))
    second = trajectory_time_mse(prediction[:, 2:], target[:, 2:], dt[:, 2:], output_range,
                                 full_duration_s=dt.sum(1))
    torch.testing.assert_close(first + second, loss)
    loss.backward()
    assert prediction.grad[0, 2].abs().sum() == 0


def test_force_metrics_use_reference_energy_and_report_absolute_error():
    reference = np.array([[1., 2.], [2., 4.]])
    prediction = reference * 1.1
    metrics = regression_metrics(reference, prediction)
    assert metrics["force_nrmse"] == pytest.approx(.1)
    np.testing.assert_allclose(metrics["mae"], [.15, .3])
    np.testing.assert_allclose(metrics["bias"], [.15, .3])
    assert metrics["reference_energy"] == 25
    zero = regression_metrics(np.zeros((2, 2)), np.ones((2, 2)))
    assert zero["force_nrmse"] is None
    assert zero["rmse"] == [1., 1.]


def test_kc_matches_known_coupled_linear_force_without_least_squares():
    frequency, points, cycles = 7., 64, 4
    time = np.arange(cycles * points + 1) / (frequency * points)
    omega = 2 * np.pi * frequency
    stiffness = np.array([[3., -.7], [.4, 5.]])
    damping = np.array([[.02, .003], [-.006, .04]])
    orbits = []
    for sign in (1, -1):
        displacement = np.column_stack((.05 * np.cos(omega * time), sign * .04 * np.sin(omega * time)))
        velocity = np.column_stack((-.05 * omega * np.sin(omega * time), sign * .04 * omega * np.cos(omega * time)))
        force = -(displacement @ stiffness.T + velocity @ damping.T)
        x = np.zeros((len(time), 12))
        x[:, :2] = displacement
        orbits.append(Trajectory(str(sign), "audit", "pair", time, x, force, {}))
    result = identify_trajectory_kc(orbits[0], orbits[1], orbits[0].force, orbits[1].force,
                                    frequency_hz=frequency, discard_cycles=3, points_per_cycle=points)
    np.testing.assert_allclose(result["k"], stiffness, rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(result["c"], damping, rtol=1e-12, atol=1e-12)


def _model() -> ThermalMemoryMLP:
    torch.manual_seed(51)
    rows = [[.01, .02, -.39, -.38, -.6, -.6, LAMBDA_PER_HZ, *FIXED_PARAMETERS],
            [.8, .8, .39, .38, .6, .6, 200 * LAMBDA_PER_HZ, *FIXED_PARAMETERS]]
    x_scaler = SelectiveMinMaxScaler().fit(pd.DataFrame(rows, columns=ALBNN_BASE_INPUT_COLS))
    y_scaler = SelectiveMinMaxScaler().fit(pd.DataFrame([[-3., -2.], [1., 3.]], columns=["fx", "fy"]))
    return ThermalMemoryMLP(Net([12, 8, 2]), x_scaler, y_scaler, hidden_size=4)


def test_training_interrupt_resume_matches_uninterrupted_and_freezes_baseline(tmp_path, monkeypatch):
    torch.set_num_threads(1)
    records = [_trajectory("one", length=5), _trajectory("two", length=9),
               _trajectory("validation", "validation", 7), _trajectory("independent", "test", 7)]
    options = {"device": "cpu", "batch_size": 2, "chunk_steps": 3,
               "max_epochs": 3, "validation_interval": 1, "seed": 45}
    uninterrupted = _model()
    initial_baseline = {k: v.clone() for k, v in uninterrupted.baseline.state_dict().items()}
    expected = fit_thermal_memory(uninterrupted, records, tmp_path / "uninterrupted",
                                  training=options, dataset_fingerprint="synthetic-dataset")
    interrupted = _model()
    original_validation = training._validation_loss
    calls = 0

    def fail_second_validation(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("Simulated process interruption")
        return original_validation(*args, **kwargs)

    monkeypatch.setattr(training, "_validation_loss", fail_second_validation)
    with pytest.raises(RuntimeError, match="Simulated process"):
        fit_thermal_memory(interrupted, records, tmp_path / "resumed", training=options,
                            dataset_fingerprint="synthetic-dataset")
    monkeypatch.setattr(training, "_validation_loss", original_validation)
    resumed = _model()
    actual = fit_thermal_memory(resumed, records, tmp_path / "resumed", training=options,
                               dataset_fingerprint="synthetic-dataset")
    assert actual["best_validation_loss"] == expected["best_validation_loss"]
    assert actual["best_epoch"] == expected["best_epoch"]
    for key, value in uninterrupted.state_dict().items():
        torch.testing.assert_close(value, resumed.state_dict()[key], rtol=0, atol=0)
    for key, value in initial_baseline.items():
        torch.testing.assert_close(value, resumed.baseline.state_dict()[key], rtol=0, atol=0)
    assert (tmp_path / "resumed" / "best_memory.pt").is_file()
    assert not (tmp_path / "resumed" / "acceptance_report.json").exists()
    with pytest.raises(ValueError, match="identity changed"):
        fit_thermal_memory(_model(), records, tmp_path / "resumed", training=options,
                            dataset_fingerprint="changed-dataset")
    changed_model = _model()
    changed_model.tau_max_s = 2.0
    with pytest.raises(ValueError, match="identity changed"):
        fit_thermal_memory(changed_model, records, tmp_path / "resumed", training=options,
                            dataset_fingerprint="synthetic-dataset")


def test_missing_physical_audits_never_become_a_pass(tmp_path):
    records = [_trajectory("independent", "test")]
    report = training.evaluate_acceptance(_model(), records, data_root=tmp_path,
                                          device=torch.device("cpu"))
    assert report["status"] == "incomplete"
    assert report["steady_preservation"]["status"] == "not_evaluated"
    assert report["time_step_consistency"]["status"] == "not_evaluated"
    assert report["kc"]["status"] == "not_evaluated"
    assert report["memory_benefit"]["status"] == "failed"
    state = report["state_correctness"]
    assert state["status"] == "failed"
    assert state["c4_boundary_correction_max_abs"] <= 5e-6
    assert state["c4_boundary_total_max_abs"] > 5e-6
    assert "baseline_c4_boundary_limitation" in state


def test_full_local_lifecycle_resumes_after_package_and_does_not_retest(tmp_path, monkeypatch):
    from ALB.surrogate.package import create_model_package

    model = _model()
    baseline = tmp_path / "baseline"
    checkpoint = tmp_path / "baseline_checkpoint.pt"
    torch.save({"architecture": [12, 8, 2], "activation": "gelu",
                "model_state_dict": model.baseline.state_dict()}, checkpoint)
    create_model_package(baseline, checkpoint=checkpoint, input_scaler=model.input_scaler,
                         output_scaler=model.output_scaler, metadata={"input_cols": ALBNN_BASE_INPUT_COLS})
    data = tmp_path / "data"
    for index, split in enumerate(("train", "validation", "test")):
        trajectory = _trajectory(split, split)
        trajectory.x[:, 0] += index * .01
        _save(data, trajectory)
    summary = {"data_ready": True, "thermal_memory_tau_bounds_s": [1e-5, .1],
               "time_scale_estimation": {"method": "synthetic_fixture"},
               "candidate_only": True, "acceptance_gaps": ["synthetic_lifecycle_only"]}
    (data / "sampling_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    config = {"baseline_package": str(baseline), "model": {"hidden_size": 4},
              "training": {"device": "cpu", "max_epochs": 1, "validation_interval": 1}}
    original = training.evaluate_acceptance
    calls = 0

    def interrupt_before_audit(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("simulated audit interruption")
        return original(*args, **kwargs)

    monkeypatch.setattr(training, "evaluate_acceptance", interrupt_before_audit)
    output = tmp_path / "output"
    with pytest.raises(RuntimeError, match="audit interruption"):
        training.train_from_config(config, data, output)
    assert (output / "model_package" / "manifest.json").is_file()
    result = training.train_from_config(config, data, output)
    assert result["status"] == "complete"
    assert result["accepted"] is False
    assert result["acceptance_status"] == "incomplete"
    assert (output / "acceptance_report.md").is_file()
    assert (output / "prediction_example.py").is_file()
    second = training.train_from_config(config, data, output)
    assert second == result
    assert calls == 2
