"""Unified causal force residuals around frozen M35, with physical-time inputs.

The optional cell discount follows Baytas et al., KDD 2017, Section 3.1.2. This
adaptation additionally gives log1p(dt / time_reference_s) to all LSTM gates.
The short/long cell decomposition is latent only: there is ONE force readout,
with no imposed split into steady and thermal force errors.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
import tempfile
from typing import Any, Mapping

import torch
from torch import Tensor, nn
from torch.nn import functional as F

from .inference import ALBNN_BASE_INPUT_COLS
from .networks import net_from_checkpoint
from .package import create_model_package, open_model_package
from .scaler_io import load_scaler
from .thermal_memory import ThermalMemoryMLP, _baseline_spec, _rotate_pair


MODEL_TYPE = "albnn_unified_residual_lstm"
CHECKPOINT_SCHEMA = "alb.unified-residual-lstm.v1"


@torch.jit.script
def _scan(projected: Tensor, recurrent_weight: Tensor, recurrent_bias: Tensor,
          h: Tensor, c: Tensor, decay: Tensor, active: Tensor,
          decomposition_weight: Tensor, decomposition_bias: Tensor,
          time_aware: bool) -> tuple[Tensor, Tensor, Tensor]:
    """Scan time-major inputs; zero-length intervals preserve caller state."""
    history = torch.jit.annotate(list[Tensor], [])
    for index in range(projected.shape[0]):
        adjusted = c
        if time_aware:
            short = torch.tanh(F.linear(c, decomposition_weight, decomposition_bias))
            adjusted = c + (decay[index] - 1.0) * short
        gates = projected[index] + F.linear(h, recurrent_weight, recurrent_bias)
        i, f, g, o = gates.chunk(4, dim=-1)
        next_c = torch.sigmoid(f) * adjusted + torch.sigmoid(i) * torch.tanh(g)
        next_h = torch.sigmoid(o) * torch.tanh(next_c)
        c = torch.where(active[index], next_c, c)
        h = torch.where(active[index], next_h, h)
        history.append(h)
    return torch.stack(history), h, c


class ThermalResidualLSTM(nn.Module):
    """Frozen M35 plus one input-and-history force residual.

    Raw inputs retain the 12-column nondimensional M35 contract. Elapsed time
    is in seconds. A learned input-conditioned initializer represents the
    dataset's equilibrated first sample; it is not an arbitrary-temperature
    cold start. State ``[B,4,2,H]`` contains h and c for four fixed C4 banks.
    Methods return new state without storing or mutating it. Callers carry
    state within a trajectory and reset it between independent trajectories.

    ``variant='lstm_dt'`` is a standard LSTM with an elapsed-time input.
    ``variant='tlstm_dt'`` also discounts a learned cell subspace by
    ``1/log(e + dt/time_reference_s)`` before the ordinary LSTM update.
    Neither discrete architecture guarantees invariance to time subdivision.
    ``residual_scale`` is one positive isotropic force scale fitted on train
    residuals only, and is also the loss normalization exposed as output_range.
    The original M35 prediction/scalers are frozen and unchanged.
    """

    def __init__(self, baseline: ThermalMemoryMLP, *, hidden_size: int = 32,
                 variant: str = "lstm_dt", time_reference_s: float = .001,
                 residual_scale: float = .01):
        super().__init__()
        if not isinstance(baseline, ThermalMemoryMLP):
            raise TypeError("baseline must be a ThermalMemoryMLP M35 adapter")
        if variant not in {"lstm_dt", "tlstm_dt"}:
            raise ValueError("variant must be lstm_dt or tlstm_dt")
        if isinstance(hidden_size, bool) or not isinstance(hidden_size, int) or hidden_size < 1:
            raise ValueError("hidden_size must be a positive integer")
        if not all(math.isfinite(v) and v > 0 for v in (time_reference_s, residual_scale)):
            raise ValueError("time reference and residual scale must be finite and positive")
        # Reuse the verified M35 transform and domain contract, never its heads.
        self.baseline = copy.deepcopy(baseline).requires_grad_(False).eval()
        self.hidden_size, self.variant = hidden_size, variant
        self.time_reference_s = float(time_reference_s)
        self.residual_scale = float(residual_scale)
        self.register_buffer("output_range", torch.full((2,), residual_scale))
        self.initializer = nn.Sequential(nn.Linear(12, 2 * hidden_size), nn.Tanh())
        self.cell = nn.LSTMCell(13, hidden_size)
        self.readout = nn.Sequential(nn.Linear(12 + hidden_size, hidden_size), nn.GELU(),
                                     nn.Linear(hidden_size, 2))
        nn.init.zeros_(self.readout[-1].weight)
        nn.init.zeros_(self.readout[-1].bias)
        # Keep common initialization identical between variants for paired runs.
        self.decomposition = nn.Linear(hidden_size, hidden_size)
        if variant == "lstm_dt":
            self.decomposition.requires_grad_(False)
        exemplar = next(self.baseline.parameters())
        self.to(device=exemplar.device, dtype=exemplar.dtype)

    def train(self, mode: bool = True):
        """Set residual training mode while keeping the entire M35 adapter frozen.

        Returns this module; the baseline remains in evaluation mode with frozen parameters.
        """
        super().train(mode)
        self.baseline.eval()
        return self

    def configuration(self) -> dict[str, Any]:
        """Return the architecture, time-unit and scaling reconstruction contract.

        The returned plain dictionary contains no weights or trajectory state.
        """
        return {"hidden_size": self.hidden_size, "variant": self.variant,
                "time_reference_s": self.time_reference_s, "residual_scale": self.residual_scale}

    def training_contract(self) -> dict[str, Any]:
        """Fingerprint frozen inference and all non-parameter model choices.

        The digest binds the baseline tensors; no model parameters are modified.
        """
        digest = hashlib.sha256()
        for key, value in sorted(self.baseline.state_dict().items()):
            digest.update(key.encode())
            digest.update(value.detach().cpu().numpy().tobytes())
        return {"model_type": MODEL_TYPE, **self.configuration(),
                "validate_domain": self.baseline.validate_domain,
                "frozen_baseline_sha256": digest.hexdigest(),
                "initialization": "learned_equilibrated_first_input", "schema": CHECKPOINT_SCHEMA}

    def _state(self, state: Tensor, x: Tensor) -> Tensor:
        if (not isinstance(state, Tensor) or state.shape != (x.shape[0], 4, 2, self.hidden_size)
                or state.device != x.device or state.dtype != x.dtype or not torch.isfinite(state).all()):
            raise ValueError("state must be finite [B,4,2,H] on the input dtype/device")
        return state

    def initialize(self, x: Tensor) -> Tensor:
        """Return learned equilibrated-start h/c state from first raw input [B,12].

        Returns [B,4,2,H] state on the same device/dtype without storing it in the model.
        """
        x = self.baseline._input(x, 2)
        return self.initializer(self.baseline._banks(x)).reshape(-1, 4, 2, self.hidden_size)

    def reset(self, x: Tensor) -> Tensor:
        """Initialize a new trajectory without modifying any previous state.

        The returned state starts from the provided equilibrated input, not a cold thermal field.
        """
        return self.initialize(x)

    def baseline_force(self, x: Tensor) -> Tensor:
        """Return the unmodified M35 force, without evaluating the residual.

        Inputs and returned [B,2] forces retain the original nondimensional contract.
        """
        return self.baseline.baseline_force(x)

    def _correction(self, banks: Tensor, hidden: Tensor) -> Tensor:
        correction = self.readout(torch.cat((banks, hidden), dim=-1)) * self.output_range
        return torch.stack([_rotate_pair(correction[..., j, :], -j) for j in range(4)], -2).mean(-2)

    def reset_force(self, x: Tensor) -> Tensor:
        """Ablate history at every input using the trained initializer/readout.

        This is neither raw M35 nor a separately trained memory-free model,
        and is not identified with the physical thermal-inertia-off force.
        """
        x = self.baseline._input(x, 2)
        banks = self.baseline._banks(x)
        state = self.initializer(banks).reshape(-1, 4, 2, self.hidden_size)
        return self.baseline.baseline_force(x) + self._correction(banks, state[..., 0, :])

    def predict_sequence(self, x: Tensor, dt: Tensor | float, state: Tensor | None = None,
                         mask: Tensor | None = None) -> tuple[Tensor, Tensor]:
        """Predict raw forces [B,T,2] and explicit state from [B,T,12] inputs.

        dt accepts a scalar, [T], or [B,T], in seconds. Only the first sample
        without supplied state may have zero dt. A boolean [B,T] mask permits
        trailing padding with zero dt; padding never advances state. Prediction
        values at padded locations must be ignored. Continuation chunks carry
        the returned state and their actual positive first interval.
        """
        x = self.baseline._input(x, 3)
        batch, steps = x.shape[:2]
        dt = torch.as_tensor(dt, device=x.device, dtype=x.dtype)
        if dt.ndim == 0:
            dt = dt.expand(batch, steps)
        elif dt.shape == (steps,):
            dt = dt[None].expand(batch, steps)
        if dt.shape != (batch, steps) or not torch.isfinite(dt).all():
            raise ValueError("dt must be finite scalar, [T], or [B,T]")
        if mask is None:
            mask = torch.ones((batch, steps), dtype=torch.bool, device=x.device)
        elif not isinstance(mask, Tensor) or mask.dtype != torch.bool or mask.shape != (batch, steps):
            raise ValueError("mask must be boolean [B,T]")
        else:
            mask = mask.to(x.device)
        if ((state is None and not mask[:, 0].all()) or (mask[:, 1:] & ~mask[:, :-1]).any()
                or (dt[~mask] != 0).any()):
            raise ValueError("padding must be a trailing suffix with zero dt")
        if state is None:
            if not (dt[:, 0] >= 0).all() or not (dt[:, 1:][mask[:, 1:]] > 0).all():
                raise ValueError("only the initial sample may have zero dt")
            state = self.initialize(x[:, 0])
        else:
            state = self._state(state, x[:, 0])
            if not (dt[mask] > 0).all():
                raise ValueError("continuation intervals must be positive")
        banks = self.baseline._banks(x)
        interval = dt / self.time_reference_s
        feature = torch.log1p(interval)[..., None, None].expand(batch, steps, 4, 1)
        gates = F.linear(torch.cat((banks, feature), -1), self.cell.weight_ih, self.cell.bias_ih)
        gates = gates.permute(1, 0, 2, 3).reshape(steps, batch * 4, -1)
        decay = (1 / torch.log(math.e + interval)).T[:, :, None, None].expand(steps, batch, 4, 1)
        active = (dt > 0).T[:, :, None, None].expand(steps, batch, 4, 1)
        hidden, h, c = _scan(gates, self.cell.weight_hh, self.cell.bias_hh,
                              state[:, :, 0].reshape(-1, self.hidden_size),
                              state[:, :, 1].reshape(-1, self.hidden_size),
                              decay.reshape(steps, batch * 4, 1), active.reshape(steps, batch * 4, 1),
                              self.decomposition.weight, self.decomposition.bias,
                              self.variant == "tlstm_dt")
        hidden = hidden.reshape(steps, batch, 4, self.hidden_size).permute(1, 0, 2, 3)
        final = torch.stack((h, c), -2).reshape(batch, 4, 2, self.hidden_size)
        base = self.baseline.baseline_force(x.reshape(-1, 12)).reshape(batch, steps, 2)
        return base + self._correction(banks, hidden), final

    def predict_step(self, x: Tensor, dt: Tensor | float, state: Tensor) -> tuple[Tensor, Tensor]:
        """Advance one positive physical interval and return force/new h/c state.

        dt is positive seconds; state ownership and commit decisions remain with the caller.
        """
        x = self.baseline._input(x, 2)
        dt = torch.as_tensor(dt, dtype=x.dtype, device=x.device)
        if dt.ndim == 0:
            dt = dt.expand(len(x))
        if dt.shape != (len(x),):
            raise ValueError("step dt must be scalar or [B]")
        force, final = self.predict_sequence(x[:, None], dt[:, None], state)
        return force[:, 0], final

    def forward(self, x: Tensor, dt: Tensor | float, state: Tensor | None = None,
                mask: Tensor | None = None) -> tuple[Tensor, Tensor]:
        """Use the differentiable sequence prediction contract for training.

        Returns force history and final state with the same rules as predict_sequence().
        """
        return self.predict_sequence(x, dt, state, mask)

    @classmethod
    def from_baseline_package(cls, path: str | Path, *, validate_domain: bool = True,
                              **kwargs) -> "ThermalResidualLSTM":
        """Construct from a hash-validated, pickle-free original M35 package.

        The original baseline weights remain frozen; kwargs configure the new residual branch.
        """
        base = ThermalMemoryMLP.from_baseline_package(path, hidden_size=1, validate_domain=validate_domain)
        return cls(base, **kwargs)


def save_thermal_residual_lstm_package(model: ThermalResidualLSTM, path: str | Path,
                                      metadata: Mapping[str, Any] | None = None):
    """Save independent safe weights/scalers with a distinct stateful model type."""
    config = model.configuration()
    config["validate_domain"] = model.baseline.validate_domain
    reserved = {"model_type": MODEL_TYPE, "input_cols": list(ALBNN_BASE_INPUT_COLS),
                "output_cols": ["fx", "fy"], "state_shape": [4, 2, model.hidden_size],
                "time_unit": "second", "residual_config": config}
    payload = dict(metadata or {})
    for key, value in reserved.items():
        if key in payload and payload[key] != value:
            raise ValueError(f"metadata conflicts with residual contract: {key}")
    payload.update(reserved)
    checkpoint = {"schema": CHECKPOINT_SCHEMA, "config": config,
                  "baseline": _baseline_spec(model.baseline.baseline),
                  "model_state_dict": {k: v.detach().cpu() for k, v in model.state_dict().items()}}
    with tempfile.TemporaryDirectory(prefix="alb-residual-lstm-") as folder:
        weights = Path(folder) / "weights.pt"
        torch.save(checkpoint, weights)
        return create_model_package(path, checkpoint=weights, input_scaler=model.baseline.input_scaler,
                                    output_scaler=model.baseline.output_scaler, metadata=payload)


def load_thermal_residual_lstm_package(path: str | Path, *, device: str | torch.device = "cpu") -> ThermalResidualLSTM:
    """Load the separate residual type, verify metadata and start with no state.

    Checks package digests and weights-only metadata, then returns an evaluation-mode model.
    """
    package = open_model_package(path)
    metadata = json.loads(package.metadata.read_text(encoding="utf-8"))
    checkpoint = torch.load(package.model, map_location="cpu", weights_only=True)
    if (metadata.get("model_type") != MODEL_TYPE or checkpoint.get("schema") != CHECKPOINT_SCHEMA
            or metadata.get("residual_config") != checkpoint.get("config")
            or metadata.get("input_cols") != list(ALBNN_BASE_INPUT_COLS)
            or metadata.get("output_cols") != ["fx", "fy"] or metadata.get("time_unit") != "second"):
        raise ValueError("unsupported or inconsistent unified residual package")
    config = dict(checkpoint["config"])
    validate_domain = config.pop("validate_domain")
    if metadata.get("state_shape") != [4, 2, config["hidden_size"]]:
        raise ValueError("inconsistent recurrent state contract")
    baseline = ThermalMemoryMLP(net_from_checkpoint(checkpoint["baseline"]), load_scaler(package.input_scaler),
                                load_scaler(package.output_scaler), hidden_size=1, validate_domain=validate_domain)
    model = ThermalResidualLSTM(baseline, **config)
    model.to(dtype=checkpoint["model_state_dict"]["output_range"].dtype)
    model.load_state_dict(checkpoint["model_state_dict"], strict=True)
    if any(not torch.isfinite(value).all() for value in model.state_dict().values()):
        raise ValueError("residual checkpoint contains non-finite parameters")
    return model.to(device).eval()
