"""Physical-time, symmetry and safe packaging tests for thermal memory."""

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("sklearn")

from ALB.surrogate.inference import ALBNN_BASE_INPUT_COLS, Net, SelectiveMinMaxScaler
from ALB.surrogate.package import load_albnn_package
from ALB.surrogate.thermal_memory import (
    FIXED_PARAMETERS,
    LAMBDA_PER_HZ,
    ThermalMemoryMLP,
    _rotate_inputs,
    _rotate_pair,
    load_thermal_memory_package,
    rebuild_m35_baseline_package,
    save_thermal_memory_package,
)


@pytest.fixture
def model():
    torch.manual_seed(83)
    rows = np.array([[.01, .02, -.39, -.38, -.6, -.6, LAMBDA_PER_HZ, *FIXED_PARAMETERS],
                     [.8, .8, .39, .38, .6, .6, 200 * LAMBDA_PER_HZ, *FIXED_PARAMETERS]])
    sx = SelectiveMinMaxScaler().fit(pd.DataFrame(rows, columns=ALBNN_BASE_INPUT_COLS))
    sy = SelectiveMinMaxScaler().fit(pd.DataFrame([[-3., -2.], [1., 3.]], columns=["fx", "fy"]))
    return ThermalMemoryMLP(Net([12, 16, 2]), sx, sy).double()


def inputs(batch=2):
    return torch.tensor([[.2, .3, .04, -.03, .2, -.1,
                          50 * LAMBDA_PER_HZ, *FIXED_PARAMETERS]], dtype=torch.float64).repeat(batch, 1)


def activate_correction(model):
    with torch.no_grad():
        model.decoder[-1].weight.normal_(0, .1)


def test_steady_anchor_and_baseline_frozen(model):
    activate_correction(model)
    x = inputs()
    state = model.initialize(x)
    force, updated = model.predict_step(x, .023, state)
    torch.testing.assert_close(updated, state, rtol=0, atol=0)
    torch.testing.assert_close(force, model.baseline_force(x), rtol=0, atol=0)
    model.train()
    assert not model.baseline.training
    assert all(not p.requires_grad for p in model.baseline.parameters())
    assert (model.tau_s > 0).all()


def test_held_input_semigroup_and_no_hidden_mutation(model):
    activate_correction(model)
    x = inputs()
    state = model.initialize(x * torch.tensor([1., 1., 1., 1., -1., -1., 1., 1., 1., 1., 1., 1.]))
    original = state.clone()
    force_full, full = model.predict_step(x, .01, state)
    _, half = model.predict_step(x, .005, state)
    force_halves, halves = model.predict_step(x, .005, half)
    torch.testing.assert_close(full, halves, rtol=1e-12, atol=1e-12)
    torch.testing.assert_close(force_full, force_halves, rtol=1e-12, atol=1e-12)
    torch.testing.assert_close(state, original, rtol=0, atol=0)


def test_four_fixed_banks_are_c4_equivariant_through_quadrant_change(model):
    activate_correction(model)
    first = inputs()
    following = first.clone()
    following[:, 0] = -.2
    sequence = torch.stack((first, following), 1)
    force, state = model(sequence, torch.tensor([0., .005], dtype=torch.float64))
    rotated = _rotate_inputs(sequence, 1)
    rotated_force, rotated_state = model(rotated, torch.tensor([0., .005], dtype=torch.float64))
    torch.testing.assert_close(rotated_force, _rotate_pair(force, 1), rtol=1e-11, atol=1e-11)
    torch.testing.assert_close(rotated_state, torch.roll(state, -1, dims=1), rtol=1e-11, atol=1e-11)


@pytest.mark.parametrize("eccentricity", [(0., 0.), (0., .2)])
def test_origin_and_axis_preserve_baseline_limitation_but_not_memory_error(model, eccentricity):
    activate_correction(model)
    x = inputs()
    x[:, :2] = torch.tensor(eccentricity, dtype=x.dtype)
    rotated = _rotate_inputs(x, 1)
    state = model.initialize(x) * .8
    force, next_state = model.predict_step(x, .001, state)
    rotated_force, rotated_state = model.predict_step(rotated, .001, torch.roll(state, -1, dims=1))
    baseline, rotated_baseline = model.baseline_force(x), model.baseline_force(rotated)
    correction = force - baseline
    rotated_correction = rotated_force - rotated_baseline
    assert (rotated_baseline - _rotate_pair(baseline, 1)).abs().max() > 1e-6
    torch.testing.assert_close(rotated_correction, _rotate_pair(correction, 1), rtol=1e-11, atol=1e-11)
    torch.testing.assert_close(rotated_state, torch.roll(next_state, -1, dims=1), rtol=1e-11, atol=1e-11)


def test_gradients_and_sequence_continuation(model):
    activate_correction(model)
    x = inputs()
    seq = x[:, None, :].repeat(1, 4, 1)
    seq[:, 1:, 4] = -.2
    times = torch.tensor([0., .001, .005, .03], dtype=torch.float64)
    full, final = model(seq, times)
    first, state = model(seq[:, :2], times[:2])
    second, ending = model(seq[:, 2:], times[2:], state)
    torch.testing.assert_close(torch.cat((first, second), 1), full)
    torch.testing.assert_close(ending, final)
    (full.square().sum()).backward()
    assert all(p.grad is None for p in model.baseline.parameters())
    for branch in (model.encoder, model.decoder):
        assert all(p.grad is not None and torch.isfinite(p.grad).all() for p in branch.parameters())
    assert model.raw_tau.grad is not None and torch.isfinite(model.raw_tau.grad).all()
    assert model.raw_tau.grad.abs().sum() > 0


def test_masked_padding_retains_last_valid_state(model):
    x = inputs()
    seq = x[:, None, :].repeat(1, 3, 1)
    seq[:, 1:, 4] = -.2
    times = torch.tensor([[0., .01, 0.], [0., .01, .02]], dtype=torch.float64)
    mask = torch.tensor([[True, True, False], [True, True, True]])
    _, state = model(seq, times, mask=mask)
    _, expected = model(seq[:1, :2], times[:1, :2])
    torch.testing.assert_close(state[:1], expected)


@pytest.mark.parametrize("bad", [0., -.1, float("nan"), float("inf")])
def test_invalid_step_leaves_state_unchanged(model, bad):
    x = inputs()
    state = model.initialize(x)
    original = state.clone()
    with pytest.raises(ValueError):
        model.predict_step(x, bad, state)
    torch.testing.assert_close(state, original, rtol=0, atol=0)


@pytest.mark.parametrize("column,value", [(0, .9), (2, .5), (4, .7), (6, 2.), (8, 1.), (1, float("nan"))])
def test_domain_and_fixed_family_validation(model, column, value):
    x = inputs()
    x[:, column] = value
    with pytest.raises(ValueError):
        model.initialize(x)


def test_state_shape_and_continuation_dt_validation(model):
    x = inputs()
    with pytest.raises(ValueError, match="state"):
        model.predict_step(x, .01, torch.zeros(2, 64, dtype=x.dtype))
    with pytest.raises(ValueError, match="positive"):
        model(x[:, None], 0., model.initialize(x))


def test_safe_memory_package_round_trip_and_stateless_rejection(model, tmp_path):
    activate_correction(model)
    path = tmp_path / "memory"
    save_thermal_memory_package(model, path)
    restored = load_thermal_memory_package(path)
    x = inputs()
    state = model.initialize(x) * .8
    expected = model.predict_step(x, .01, state)
    actual = restored.predict_step(x, .01, state)
    for left, right in zip(expected, actual):
        torch.testing.assert_close(left, right, rtol=0, atol=0)
    assert not list(path.glob("*.pkl"))
    with pytest.raises(ValueError, match="only self-contained albnn_mlp"):
        load_albnn_package(path)
    with pytest.raises(FileExistsError):
        save_thermal_memory_package(model, path)


def test_optional_static_force_reset_and_safe_package(model, tmp_path):
    memory = ThermalMemoryMLP(model.baseline, model.input_scaler, model.output_scaler,
                              static_correction=True).double()
    x = inputs()
    torch.testing.assert_close(memory.steady_force(x), memory.baseline_force(x), rtol=0, atol=0)
    with torch.no_grad():
        memory.static_head[-1].weight.normal_(0, .05)
        memory.decoder[-1].weight.normal_(0, .05)
    steady = memory.steady_force(x)
    assert (steady - memory.baseline_force(x)).abs().max() > 1e-6
    state = memory.reset(x)
    force, next_state = memory.predict_step(x, .01, state)
    torch.testing.assert_close(force, steady, rtol=1e-12, atol=1e-12)
    torch.testing.assert_close(next_state, state, rtol=1e-12, atol=1e-12)
    changed = x.clone()
    changed[:, 4] *= -.5
    sequence, _ = memory.predict_sequence(torch.stack((x, changed), 1),
                                          torch.tensor([0., .01], dtype=x.dtype))
    step, _ = memory.predict_step(changed, .01, state)
    torch.testing.assert_close(sequence[:, 0], steady, rtol=1e-12, atol=1e-12)
    torch.testing.assert_close(sequence[:, 1], step, rtol=1e-12, atol=1e-12)
    (sequence.square().sum()).backward()
    assert all(p.grad is not None and torch.isfinite(p.grad).all()
               for p in memory.static_head.parameters())
    path = tmp_path / "static_memory"
    save_thermal_memory_package(memory, path)
    loaded = load_thermal_memory_package(path)
    assert loaded.static_correction
    torch.testing.assert_close(loaded.steady_force(x), steady, rtol=0, atol=0)


def test_real_m35_pickle_free_rebuild_parity(tmp_path):
    root = Path(__file__).resolve().parents[3].parent / "SURROGATE_TRAIN"
    source = root / "models/M0035_s8b_s0011_enormlt0p85_vnormlt0p4_edotvlt0p195_base12_mlp_minmax01_gelu_adamw_p1000_20260609"
    if not (source / "validation_predictions.csv").is_file():
        pytest.skip("local M35 reference data is not present")
    audit = rebuild_m35_baseline_package(source, tmp_path / "baseline")
    assert audit["maximum_absolute_prediction_difference"] <= 5e-6
    assert audit["unpickled_scalers"] is False
    memory = ThermalMemoryMLP.from_baseline_package(tmp_path / "baseline")
    validation = pd.read_csv(source / "validation_predictions.csv")
    x = torch.tensor(validation[ALBNN_BASE_INPUT_COLS].to_numpy(), dtype=torch.float32)
    with torch.inference_mode():
        predictions = memory.baseline_force(x).numpy()
    expected = validation[["pred_fx", "pred_fy"]].to_numpy()
    np.testing.assert_allclose(predictions, expected, rtol=0, atol=5e-6)
