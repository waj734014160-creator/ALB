"""Verify time-aware recurrence, causal state ownership and safe force packaging."""

import copy
import math

import numpy as np
import pandas as pd
import pytest
import torch

from ALB.surrogate.inference import ALBNN_BASE_INPUT_COLS, Net, SelectiveMinMaxScaler
from ALB.surrogate.thermal_memory import FIXED_PARAMETERS, LAMBDA_PER_HZ, ThermalMemoryMLP, _rotate_inputs, _rotate_pair
from ALB.surrogate.thermal_residual_lstm import (
    ThermalResidualLSTM, load_thermal_residual_lstm_package, save_thermal_residual_lstm_package,
)


@pytest.fixture(params=["lstm_dt", "tlstm_dt"])
def model(request):
    torch.manual_seed(89)
    rows = np.array([[.01, .02, -.39, -.38, -.6, -.6, LAMBDA_PER_HZ, *FIXED_PARAMETERS],
                     [.8, .8, .39, .38, .6, .6, 200 * LAMBDA_PER_HZ, *FIXED_PARAMETERS]])
    sx = SelectiveMinMaxScaler().fit(pd.DataFrame(rows, columns=ALBNN_BASE_INPUT_COLS))
    sy = SelectiveMinMaxScaler().fit(pd.DataFrame([[-3., -2.], [1., 3.]], columns=["fx", "fy"]))
    base = ThermalMemoryMLP(Net([12, 8, 2]), sx, sy, hidden_size=1)
    return ThermalResidualLSTM(base, hidden_size=5, variant=request.param).double()


def inputs(steps=9):
    x = torch.tensor([.2, .3, .04, -.03, .2, -.1, 50 * LAMBDA_PER_HZ, *FIXED_PARAMETERS], dtype=torch.float64)
    x = x[None, None].repeat(2, steps, 1)
    x[:, :, 0] = torch.linspace(.2, -.2, steps)
    return x


def activate(model):
    with torch.no_grad():
        model.readout[-1].weight.normal_(0, .2)


def test_zero_head_is_m35_and_frozen_gradients(model):
    x = inputs()
    y, _ = model(x, .001)
    torch.testing.assert_close(y.flatten(0, 1), model.baseline_force(x.flatten(0, 1)), rtol=0, atol=0)
    activate(model)
    y, _ = model(x, .001)
    y.square().sum().backward()
    assert all(p.grad is None and not p.requires_grad for p in model.baseline.parameters())
    assert model.cell.weight_hh.grad.abs().sum() > 0
    model.train()
    assert not model.baseline.training


def test_one_update_matches_paper_and_torch_lstm_cell(model):
    x = inputs(2)[:, 1]
    state = model.initialize(inputs(2)[:, 0])
    dt = .0007
    adjusted = state[:, :, 1].reshape(-1, model.hidden_size)
    hidden = state[:, :, 0].reshape(-1, model.hidden_size)
    if model.variant == "tlstm_dt":
        short = torch.tanh(model.decomposition(adjusted))
        discount = 1 / math.log(math.e + dt / model.time_reference_s)
        adjusted = adjusted - short + discount * short
    feature = torch.cat((model.baseline._banks(x), torch.full((2, 4, 1), math.log1p(dt / model.time_reference_s), dtype=x.dtype)), -1)
    expected_h, expected_c = model.cell(feature.reshape(-1, 13), (hidden, adjusted))
    _, result = model.predict_step(x, dt, state)
    torch.testing.assert_close(result[:, :, 0].reshape_as(expected_h), expected_h, rtol=1e-7, atol=1e-9)
    torch.testing.assert_close(result[:, :, 1].reshape_as(expected_c), expected_c, rtol=1e-7, atol=1e-9)


def test_causal_step_chunk_padding_and_no_mutation(model):
    activate(model)
    x = inputs()
    dt = torch.tensor([0, .001, .002, .003, .001, .002, .002, .004, .001], dtype=x.dtype)
    whole, final = model(x, dt)
    state = model.initialize(x[:, 0])
    snapshot = state.clone()
    first_state = state
    out = [model.reset_force(x[:, 0])]
    for t in range(1, x.shape[1]):
        force, state = model.predict_step(x[:, t], dt[t], state)
        out.append(force)
    torch.testing.assert_close(torch.stack(out, 1), whole, rtol=1e-12, atol=1e-12)
    torch.testing.assert_close(state, final, rtol=1e-12, atol=1e-12)
    torch.testing.assert_close(first_state, snapshot, rtol=0, atol=0)
    left, mid = model(x[:, :4], dt[:4])
    right, last = model(x[:, 4:], dt[4:], mid)
    torch.testing.assert_close(torch.cat((left, right), 1), whole, rtol=1e-12, atol=1e-12)
    torch.testing.assert_close(last, final, rtol=1e-12, atol=1e-12)
    future = x.clone()
    future[:, 4:, 4] *= -1
    changed, _ = model(future, dt)
    torch.testing.assert_close(changed[:, :4], whole[:, :4], rtol=0, atol=0)
    mask = torch.ones(x.shape[:2], dtype=torch.bool)
    mask[0, 4:] = False
    padded_dt = dt[None].repeat(2, 1)
    padded_dt[0, 4:] = 0
    padded, last = model(x, padded_dt, mask=mask)
    torch.testing.assert_close(last[:1], mid[:1], rtol=1e-12, atol=1e-12)
    torch.testing.assert_close(padded[0, :4], whole[0, :4], rtol=1e-12, atol=1e-12)


def test_c4_residual_and_time_rescaling(model):
    activate(model)
    x = inputs()
    force, state = model(x, .003)
    rotated = _rotate_inputs(x, 1)
    other, other_state = model(rotated, .003)
    base = model.baseline_force(x.flatten(0, 1)).reshape_as(force)
    other_base = model.baseline_force(rotated.flatten(0, 1)).reshape_as(force)
    torch.testing.assert_close(other - other_base, _rotate_pair(force - base, 1), rtol=1e-10, atol=1e-12)
    torch.testing.assert_close(other_state, torch.roll(state, -1, 1), rtol=1e-10, atol=1e-12)
    scaled = copy.deepcopy(model)
    scaled.time_reference_s *= 1000
    # Internal ratio equivalence; the public API still requires seconds.
    equivalent, _ = scaled(x, 3.)
    torch.testing.assert_close(equivalent, force, rtol=1e-12, atol=1e-12)


def test_package_roundtrip_and_reserved_contract(model, tmp_path):
    activate(model)
    package = tmp_path / "package"
    save_thermal_residual_lstm_package(model, package)
    restored = load_thermal_residual_lstm_package(package)
    for key, value in model.state_dict().items():
        torch.testing.assert_close(restored.state_dict()[key], value, rtol=0, atol=0)
    expected, _ = model(inputs(), .001)
    actual, _ = restored(inputs(), .001)
    torch.testing.assert_close(actual, expected, rtol=0, atol=0)
    with pytest.raises(ValueError, match="conflicts"):
        save_thermal_residual_lstm_package(model, tmp_path / "bad", {"time_unit": "ms"})


def test_reject_invalid_time_and_state(model):
    x = inputs(3)
    with pytest.raises(ValueError, match="only the initial"):
        model(x, torch.tensor([0., 0., .001]))
    with pytest.raises(ValueError, match="continuation"):
        model.predict_step(x[:, 0], 0., model.initialize(x[:, 0]))
    with pytest.raises(ValueError, match="state must"):
        model(x, .001, torch.zeros(2, 4, 5))
    with pytest.raises(ValueError, match="padding"):
        model(x, torch.tensor([0., 0., .001]), mask=torch.tensor([[True, False, True]]).repeat(2, 1))
