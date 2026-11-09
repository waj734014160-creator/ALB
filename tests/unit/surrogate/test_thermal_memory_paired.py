"""Paired thermal-label supervision must isolate memory and preserve histories."""

from dataclasses import replace

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from ALB.surrogate.training.thermal_memory_training import (
    DatasetGateError, Trajectory, _paired_supervision_loss, fit_thermal_memory,
)


class _AnalyticHeads(torch.nn.Module):
    """Independent static and history branches expose gradient contamination."""

    def __init__(self):
        super().__init__()
        self.bias = torch.nn.Parameter(torch.tensor(3.0))
        self.memory = torch.nn.Parameter(torch.tensor(0.4))
        self.output_range = torch.tensor([1.0, 2.0])

    def steady_force(self, x):
        return self.bias.expand(len(x), 2)


def _record(length=5, paired=True):
    time = np.arange(length, dtype=float) * 0.01
    quasi = np.ones((length, 2)) * 2
    force = quasi + time[:, None] * 5
    return Trajectory("pair", "train", "one_group", time,
                      np.zeros((length, 12)), force, {}, quasi if paired else None)


def test_memory_loss_cancels_static_gradients_and_chunks_add_exactly():
    model = _AnalyticHeads()
    record = _record()
    x = torch.zeros((1, 5, 12))
    dt = torch.tensor(record.dt_s, dtype=torch.float32)[None]
    target = torch.tensor(record.force, dtype=torch.float32)[None]
    prediction = model.bias + model.memory * torch.arange(5)[None, :, None].expand(1, 5, 2)
    kwargs = dict(memory_weight=2.0, steady_weight=0.0)
    full = _paired_supervision_loss(model, [record], x, prediction, target, dt,
                                    dt.sum(1), start=0, **kwargs)
    parts = sum(_paired_supervision_loss(
        model, [record], x[:, a:b], prediction[:, a:b], target[:, a:b], dt[:, a:b],
        dt.sum(1), start=a, **kwargs) for a, b in [(0, 3), (3, 5)])
    torch.testing.assert_close(full, parts)
    full.backward()
    assert model.bias.grad.item() == pytest.approx(0.0, abs=1e-7)
    assert abs(model.memory.grad.item()) > 0


def test_mixed_batch_padding_keeps_pair_population_weight():
    model = _AnalyticHeads()
    one = _record(length=3)
    two = replace(_record(5, paired=False), trajectory_id="other")
    x = torch.zeros(2, 5, 12)
    dt = torch.tensor([[0, .01, .01, 0, 0], [0, .01, .01, .01, .01]])
    target = torch.zeros(2, 5, 2)
    target[0, :3] = torch.tensor(one.force)
    target[0, 3:] = torch.tensor(one.force[-1])
    prediction = torch.ones(2, 5, 2) * model.bias
    kwargs = dict(memory_weight=1.0, steady_weight=1.0)
    mixed = _paired_supervision_loss(model, [one, two], x, prediction, target, dt,
                                     dt.sum(1), start=0, **kwargs)
    single = _paired_supervision_loss(model, [one], x[:1, :3], prediction[:1, :3],
                                      target[:1, :3], dt[:1, :3], dt[:1].sum(1),
                                      start=0, **kwargs)
    torch.testing.assert_close(mixed * 2, single)


@pytest.mark.parametrize("split", ["validation", "test", "audit"])
def test_pair_labels_cannot_enter_held_out_selection(tmp_path, split):
    with pytest.raises(DatasetGateError, match="restricted to training"):
        fit_thermal_memory(None, [replace(_record(), split=split)], tmp_path,
                           dataset_fingerprint="irrelevant")


def test_pair_initial_field_mismatch_rejected_before_training(tmp_path):
    record = _record()
    bad = record.quasisteady_force.copy()
    bad[0, 0] += .01
    with pytest.raises(DatasetGateError, match="initial force"):
        fit_thermal_memory(None, [replace(record, quasisteady_force=bad)], tmp_path,
                           dataset_fingerprint="irrelevant")


def test_missing_pairs_cannot_silently_disable_requested_loss(tmp_path):
    with pytest.raises(DatasetGateError, match="require paired training labels"):
        fit_thermal_memory(None, [_record(paired=False)], tmp_path,
                           training={"paired_memory_loss_weight": 1},
                           dataset_fingerprint="irrelevant")


def test_pair_labels_are_part_of_resume_identity_and_baseline_stays_frozen(tmp_path):
    import pandas as pd
    from ALB.surrogate.inference import ALBNN_BASE_INPUT_COLS, Net, SelectiveMinMaxScaler
    from ALB.surrogate.thermal_memory import ThermalMemoryMLP

    torch.set_num_threads(1)
    torch.manual_seed(18)
    sx = SelectiveMinMaxScaler().fit(pd.DataFrame(
        [np.zeros(12), np.ones(12)], columns=ALBNN_BASE_INPUT_COLS))
    sy = SelectiveMinMaxScaler().fit(pd.DataFrame([[0., 0.], [3., 4.]], columns=["fx", "fy"]))
    model = ThermalMemoryMLP(Net([12, 4, 2]), sx, sy, hidden_size=4,
                             static_correction=True, validate_domain=False)
    baseline = {k: v.clone() for k, v in model.baseline.state_dict().items()}
    records = [_record(), replace(_record(paired=False), split="validation", trajectory_id="valid")]
    options = {"device": "cpu", "max_epochs": 1, "validation_interval": 1,
               "chunk_steps": 3, "paired_memory_loss_weight": 2.0,
               "paired_steady_loss_weight": 1.0}
    result = fit_thermal_memory(model, records, tmp_path, training=options, dataset_fingerprint="same")
    assert result["epochs_completed"] == 1
    for key, value in baseline.items():
        assert torch.equal(model.baseline.state_dict()[key], value)
    changed = records[0].quasisteady_force.copy()
    changed[2, 0] += .01
    records[0] = replace(records[0], quasisteady_force=changed)
    with pytest.raises(ValueError, match="identity changed"):
        fit_thermal_memory(model, records, tmp_path, training=options, dataset_fingerprint="same")
