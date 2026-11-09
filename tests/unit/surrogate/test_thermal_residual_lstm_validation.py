"""Exercise scripted recurrent training/validation mode transitions."""
import math

import numpy as np
import pandas as pd
import pytest
import torch

from ALB.surrogate.inference import ALBNN_BASE_INPUT_COLS, Net, SelectiveMinMaxScaler
from ALB.surrogate.thermal_memory import FIXED_PARAMETERS, LAMBDA_PER_HZ, ThermalMemoryMLP
from ALB.surrogate.thermal_residual_lstm import ThermalResidualLSTM
from ALB.surrogate.training.thermal_memory_training import Trajectory, _validation_loss


@pytest.mark.parametrize("device_name", ["cpu", "cuda"])
def test_scripted_validation_after_backward_preserves_training(monkeypatch, device_name):
    if device_name == "cuda" and not torch.cuda.is_available():
        pytest.skip("CUDA is unavailable")
    device = torch.device(device_name)
    torch.manual_seed(89)
    rows = np.array([[.01, .02, -.39, -.38, -.6, -.6, LAMBDA_PER_HZ, *FIXED_PARAMETERS],
                     [.8, .8, .39, .38, .6, .6, 200 * LAMBDA_PER_HZ, *FIXED_PARAMETERS]])
    sx = SelectiveMinMaxScaler().fit(pd.DataFrame(rows, columns=ALBNN_BASE_INPUT_COLS))
    sy = SelectiveMinMaxScaler().fit(pd.DataFrame([[-3., -2.], [1., 3.]], columns=["fx", "fy"]))
    base = ThermalMemoryMLP(Net([12, 8, 2]), sx, sy, hidden_size=1)
    model = ThermalResidualLSTM(base, hidden_size=5, variant="tlstm_dt").to(device)
    row = np.array([.2, .3, .04, -.03, .2, -.1, 50 * LAMBDA_PER_HZ, *FIXED_PARAMETERS])
    records = [Trajectory(str(n), "validation", str(n), np.arange(n) * .001,
                          np.tile(row, (n, 1)), np.zeros((n, 2)), {}) for n in [9, 17]]
    x = torch.tensor(records[0].x[None], dtype=torch.float32, device=device)
    dt = torch.tensor(records[0].dt_s, dtype=torch.float32, device=device)
    for _ in range(3):
        model.train()
        model.zero_grad(set_to_none=True)
        model.predict_sequence(x, dt)[0].square().mean().backward()
    gradients = {name: p.grad.clone() for name, p in model.named_parameters() if p.grad is not None}
    original = model.predict_sequence
    observed_batches = []

    def predict_validation(inputs, intervals, state=None, mask=None):
        # TorchScript can save ordinary tensors internally even with no backward.
        assert not torch.is_grad_enabled()
        assert not torch.is_inference(inputs)
        assert not torch.is_inference(intervals)
        observed_batches.append(inputs.shape)
        return original(inputs, intervals, state, mask)

    monkeypatch.setattr(model, "predict_sequence", predict_validation)
    losses = [_validation_loss(model, records, device, 2) for _ in range(3)]
    assert observed_batches == [torch.Size([2, 17, 12])] * 3
    assert all(math.isfinite(value) for value in losses)
    assert losses == pytest.approx([losses[0]] * 3, rel=0, abs=0)
    for name, parameter in model.named_parameters():
        if name in gradients:
            torch.testing.assert_close(parameter.grad, gradients[name], rtol=0, atol=0)
    monkeypatch.setattr(model, "predict_sequence", original)
    model.train()
    model.zero_grad(set_to_none=True)
    model.predict_sequence(x, dt)[0].square().mean().backward()
    assert torch.isfinite(model.readout[-1].weight.grad).all()
    assert all(p.grad is None for p in model.baseline.parameters())
