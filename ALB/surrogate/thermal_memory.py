"""Physical-time thermal memory around a frozen M35 force surrogate.

Four fixed C4 coordinate banks share one encoder and decoder. Their states never
change coordinate frames when an orbit crosses a quadrant boundary. The original
MLP uses its historical canonical-quadrant transform; only the memory correction
is averaged over the four banks. Public predictions return new state explicitly.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
from typing import Any, Mapping

import numpy as np
import torch
from torch import Tensor, nn

from .inference import ALBNN_BASE_INPUT_COLS, SelectiveMinMaxScaler
from .networks import Net, net_from_checkpoint
from .package import create_model_package, open_model_package
from .scaler_io import load_scaler


MODEL_TYPE = "albnn_thermal_memory_mlp"
CHECKPOINT_SCHEMA = "alb.thermal-memory-checkpoint.v1"
LAMBDA_PER_HZ = 0.006563684651250103
FIXED_PARAMETERS = (0.10837155963302753, 0.75, 1.3457122291523556,
                    0.20818792014191256, 0.009778479703566049)


def _rotate_pair(value: Tensor, turns: int) -> Tensor:
    """Rotate vectors clockwise by a fixed integer number of quarter turns."""
    turns %= 4
    if turns == 0:
        return value
    x, y = value.unbind(-1)
    if turns == 1:
        return torch.stack((y, -x), -1)
    if turns == 2:
        return -value
    return torch.stack((-y, x), -1)


def _rotate_inputs(value: Tensor, turns: int) -> Tensor:
    return torch.cat(tuple(_rotate_pair(value[..., i:i + 2], turns)
                           for i in (0, 2, 4)) + (value[..., 6:],), -1)


def _scaler_arrays(scaler: object, columns: list[str]) -> tuple[np.ndarray, np.ndarray]:
    if not isinstance(scaler, SelectiveMinMaxScaler):
        raise ValueError("thermal memory requires a SelectiveMinMaxScaler")
    if (tuple(scaler.feature_range) != (0.0, 1.0)
            or tuple(scaler.pass_through_columns)
            or list(scaler.feature_names_in_) != columns
            or list(scaler.scale_columns_) != columns):
        raise ValueError("scaler must match the exact ordered M35 minmax01 contract")
    lower = np.asarray(scaler.data_min_, dtype=np.float64)
    span = np.asarray(scaler.data_range_, dtype=np.float64)
    if (lower.shape != (len(columns),) or span.shape != lower.shape
            or not np.isfinite(lower).all() or not np.isfinite(span).all()
            or np.any(span < 0)):
        raise ValueError("invalid fitted scaler arrays")
    return lower, span


class ThermalMemoryMLP(nn.Module):
    """Frozen M35 plus a steady-anchored, C4-equivariant thermal correction.

    Parameters
    ----------
    baseline
        A ``Net`` with 12 normalized inputs and two normalized force outputs.
        A private copy is frozen, so construction never mutates the caller's net.
    input_scaler, output_scaler
        Original M35 minmax01 scalers in the published input/output order.
    hidden_size
        Number of latent states in each of four fixed coordinate banks.
    tau_min_s, tau_max_s
        Strictly positive bounds of trainable relaxation times, in seconds.
    validate_domain
        Check the M35 input envelope and fixed scalar parameters on every call.
    static_correction
        Add a C4-averaged equilibrium force head. Disabled by default so legacy
        packages retain exact frozen-M35 equilibrium behavior.

    Notes
    -----
    External inputs are raw nondimensional ``[B, 12]`` or ``[B, T, 12]``.
    State is a floating tensor ``[B, 4, hidden_size]`` on the model's device.
    The step input is held over its time interval; force is evaluated after the
    exponential state update. No method implicitly commits or stores state.
    The correction and latent banks are C4 equivariant, including zero
    eccentricity. The unchanged M35 quadrant wrapper has ambiguous canonical
    choices on the coordinate axes and origin, so the total force inherits its
    measured symmetry error there. Strict global equivariance is not claimed.
    """

    def __init__(self, baseline: Net, input_scaler: object, output_scaler: object,
                 *, hidden_size: int = 64, tau_min_s: float = 1e-6,
                 tau_max_s: float = 1.0, validate_domain: bool = True,
                 static_correction: bool = False):
        super().__init__()
        if not isinstance(baseline, Net):
            raise TypeError("baseline must be an ALBNN Net")
        if baseline.layers[0].in_features != 12 or baseline.layers[-1].out_features != 2:
            raise ValueError("baseline must have 12 inputs and two force outputs")
        if isinstance(hidden_size, bool) or not isinstance(hidden_size, int) or hidden_size < 1:
            raise ValueError("hidden_size must be a positive integer")
        if not np.isfinite([tau_min_s, tau_max_s]).all() or not 0 < tau_min_s < tau_max_s:
            raise ValueError("require finite 0 < tau_min_s < tau_max_s")
        x_min, x_range = _scaler_arrays(input_scaler, list(ALBNN_BASE_INPUT_COLS))
        y_min, y_range = _scaler_arrays(output_scaler, ["fx", "fy"])
        if np.any(y_range <= 0):
            raise ValueError("force scaler must have positive ranges")
        self.baseline = copy.deepcopy(baseline).requires_grad_(False).eval()
        self.input_scaler = copy.deepcopy(input_scaler)
        self.output_scaler = copy.deepcopy(output_scaler)
        self.hidden_size = hidden_size
        self.tau_min_s, self.tau_max_s = float(tau_min_s), float(tau_max_s)
        self.validate_domain = bool(validate_domain)
        self.static_correction = bool(static_correction)
        for name, value in (("input_min", x_min), ("input_range", x_range),
                            ("output_min", y_min), ("output_range", y_range)):
            self.register_buffer(name, torch.tensor(value, dtype=torch.float32))
        center = np.r_[np.zeros(6), LAMBDA_PER_HZ * 100.5, FIXED_PARAMETERS]
        scale = np.r_[[.85, .85, .4, .4, .6, .6], LAMBDA_PER_HZ * 99.5, np.ones(5)]
        self.register_buffer("memory_center", torch.tensor(center, dtype=torch.float32))
        self.register_buffer("memory_scale", torch.tensor(scale, dtype=torch.float32))
        self.encoder = nn.Sequential(nn.Linear(12, hidden_size), nn.GELU(),
                                     nn.Linear(hidden_size, hidden_size), nn.Tanh())
        self.decoder = nn.Sequential(nn.Linear(12 + hidden_size, hidden_size),
                                     nn.GELU(), nn.Linear(hidden_size, 2))
        self.static_head = (nn.Sequential(nn.Linear(12, hidden_size), nn.GELU(),
                                          nn.Linear(hidden_size, hidden_size), nn.GELU(),
                                          nn.Linear(hidden_size, 2))
                            if self.static_correction else None)
        nn.init.zeros_(self.decoder[-1].weight)
        nn.init.zeros_(self.decoder[-1].bias)
        if self.static_head is not None:
            nn.init.zeros_(self.static_head[-1].weight)
            nn.init.zeros_(self.static_head[-1].bias)
        initial = torch.logspace(np.log10(tau_min_s * 1.01),
                                 np.log10(tau_max_s * .99), hidden_size)
        fraction = ((initial - tau_min_s) / (tau_max_s - tau_min_s)).clamp(1e-6, 1 - 1e-6)
        self.raw_tau = nn.Parameter(torch.logit(fraction))
        # Construction preserves a supplied GPU/double baseline's placement.
        exemplar = next(self.baseline.parameters())
        self.to(device=exemplar.device, dtype=exemplar.dtype)

    @property
    def tau_s(self) -> Tensor:
        """Return differentiable positive relaxation times in physical seconds.

        The returned ``[hidden_size]`` tensor is shared by all C4 banks.
        """
        return self.tau_min_s + (self.tau_max_s - self.tau_min_s) * self.raw_tau.sigmoid()

    def train(self, mode: bool = True):
        """Change branch training mode while keeping the frozen baseline in eval.

        Returns this module, following the standard Torch module convention.
        """
        super().train(mode)
        self.baseline.eval()
        return self

    def _input(self, x: Tensor, ndim: int) -> Tensor:
        if not isinstance(x, Tensor) or not x.is_floating_point():
            raise TypeError("x must be a floating Torch tensor")
        if x.ndim != ndim or x.shape[-1] != 12 or any(size == 0 for size in x.shape):
            raise ValueError(f"x must have nonempty shape {'[B,12]' if ndim == 2 else '[B,T,12]'}")
        if not torch.isfinite(x).all():
            raise ValueError("inputs must be finite")
        x = x.to(device=self.raw_tau.device, dtype=self.raw_tau.dtype)
        if not torch.isfinite(x).all():
            raise ValueError("inputs overflow the model dtype")
        if self.validate_domain:
            valid = ((torch.linalg.vector_norm(x[..., :2], dim=-1) < .85)
                     & (torch.linalg.vector_norm(x[..., 2:4], dim=-1) < .4)
                     & ((x[..., :2] * x[..., 2:4]).sum(-1) < .195)
                     & (x[..., 4:6].abs() <= .6000001).all(-1)
                     & (x[..., 6] >= LAMBDA_PER_HZ - 1e-7)
                     & (x[..., 6] <= 200 * LAMBDA_PER_HZ + 1e-7)
                     & torch.isclose(x[..., 7:], self.memory_center[7:],
                                     rtol=1e-6, atol=1e-8).all(-1))
            if not valid.all():
                raise ValueError("input lies outside the fixed M35 sampling domain")
        return x

    def _state(self, state: Tensor, x: Tensor) -> Tensor:
        if (not isinstance(state, Tensor) or not state.is_floating_point()
                or state.shape != (x.shape[0], 4, self.hidden_size)):
            raise ValueError("state must have shape [B,4,hidden_size]")
        if state.device != x.device or state.dtype != x.dtype:
            raise ValueError("state must share the model input device and dtype")
        if not torch.isfinite(state).all():
            raise ValueError("state must be finite")
        return state

    def _banks(self, x: Tensor) -> Tensor:
        return torch.stack(tuple((_rotate_inputs(x, j) - self.memory_center)
                                 / self.memory_scale for j in range(4)), dim=-2)

    def _static_force(self, banks: Tensor) -> Tensor:
        """Return a C4-averaged equilibrium force correction in raw units."""
        if self.static_head is None:
            return torch.zeros((*banks.shape[:-2], 2), device=banks.device,
                               dtype=banks.dtype)
        correction = self.static_head(banks) * self.output_range
        return torch.stack(tuple(_rotate_pair(correction[..., j, :], -j)
                                 for j in range(4)), dim=-2).mean(-2)

    def initialize(self, x: Tensor) -> Tensor:
        """Return differentiable steady latent state for ``x[B,12]``.

        The returned ``[B,4,hidden_size]`` state belongs to the caller.
        """
        return self.encoder(self._banks(self._input(x, 2)))

    def reset(self, x: Tensor) -> Tensor:
        """Return a fresh steady state; no existing state is modified.

        This is the explicit reset equivalent of ``initialize(x)``.
        """
        return self.initialize(x)

    def _baseline_force(self, x: Tensor) -> Tensor:
        ex, ey = x[:, 0], x[:, 1]
        turns = torch.where(ex < 0, torch.where(ey < 0, 2, 1),
                            torch.where(ey < 0, 3, 0))
        alternatives = torch.stack(tuple(_rotate_inputs(x, j) for j in range(4)), 1)
        canonical = alternatives[torch.arange(len(x), device=x.device), turns]
        safe_range = torch.where(self.input_range > 0, self.input_range, 1.)
        scaled = torch.where(self.input_range > 0,
                             (canonical - self.input_min) / safe_range, .5)
        force = self.baseline(scaled) * self.output_range + self.output_min
        restored = torch.stack(tuple(_rotate_pair(force, -j) for j in range(4)), 1)
        return restored[torch.arange(len(x), device=x.device), turns]

    def baseline_force(self, x: Tensor) -> Tensor:
        """Return the frozen original M35 C4 force in raw nondimensional units.

        No memory state is consumed or advanced; the result has shape ``[B,2]``.
        """
        return self._baseline_force(self._input(x, 2))

    def steady_force(self, x: Tensor) -> Tensor:
        """Return frozen M35 plus the learned steady correction without advancing state.

        The result has raw nondimensional force units and shape ``[B,2]``.
        Calling ``reset(x)`` and then evaluating the same input gives this force.
        """
        x = self._input(x, 2)
        return self._baseline_force(x) + self._static_force(self._banks(x))

    def _advance(self, x: Tensor, dt: Tensor, state: Tensor) -> tuple[Tensor, Tensor]:
        banks = self._banks(x)
        equilibrium = self.encoder(banks)
        # expm1 retains accuracy when the accepted time step is much smaller
        # than a relaxation time. No caller-owned tensor is changed in place.
        gain = -torch.expm1(-dt[:, None, None] / self.tau_s[None, None, :])
        next_state = state + gain * (equilibrium - state)
        correction = (self.decoder(torch.cat((banks, next_state), -1))
                      - self.decoder(torch.cat((banks, equilibrium), -1)))
        # Convert each vector to raw force units BEFORE restoring coordinates.
        correction = correction * self.output_range
        correction = torch.stack(tuple(_rotate_pair(correction[:, j], -j)
                                       for j in range(4)), 1).mean(1)
        return self._baseline_force(x) + self._static_force(banks) + correction, next_state

    def predict_step(self, x: Tensor, dt: Tensor | float,
                     state: Tensor) -> tuple[Tensor, Tensor]:
        """Advance held input over positive seconds and return force/new state.

        ``dt`` is one positive scalar or a ``[B]`` tensor. Invalid inputs raise
        before the update; state ownership and commit timing remain with callers.
        """
        x = self._input(x, 2)
        state = self._state(state, x)
        dt = torch.as_tensor(dt, device=x.device, dtype=x.dtype)
        if dt.ndim == 0:
            dt = dt.expand(x.shape[0])
        if dt.shape != (x.shape[0],) or not torch.isfinite(dt).all() or not (dt > 0).all():
            raise ValueError("dt must be a finite positive scalar or [B] tensor")
        return self._advance(x, dt, state)

    def predict_sequence(self, x: Tensor, dt: Tensor | float,
                         state: Tensor | None = None,
                         mask: Tensor | None = None) -> tuple[Tensor, Tensor]:
        """Predict ``[B,T,12]`` histories with scalar, ``[T]`` or ``[B,T]`` dt.

        With no supplied state, initialization uses the first input's steady
        state. Only that initial time step may be zero. With a supplied state,
        every interval must be positive, including the first interval of a
        continuation block. Optional boolean ``mask[B,T]`` marks valid samples;
        false entries must be a trailing padded suffix and have zero dt. Padding
        keeps state unchanged. Returns ``[B,T,2]`` forces and final latent state.
        """
        x = self._input(x, 3)
        dt = torch.as_tensor(dt, device=x.device, dtype=x.dtype)
        if dt.ndim == 0:
            dt = dt.expand(x.shape[:2])
        elif dt.shape == (x.shape[1],):
            dt = dt[None, :].expand(x.shape[:2])
        if dt.shape != x.shape[:2] or not torch.isfinite(dt).all():
            raise ValueError("sequence dt must be finite scalar, [T], or [B,T]")
        if mask is None:
            mask = torch.ones(x.shape[:2], dtype=torch.bool, device=x.device)
        elif (not isinstance(mask, Tensor) or mask.dtype != torch.bool
              or mask.shape != x.shape[:2]):
            raise ValueError("mask must be a boolean [B,T] tensor")
        else:
            mask = mask.to(x.device)
        if ((state is None and not mask[:, 0].all()) or (mask[:, 1:] & ~mask[:, :-1]).any()
                or (dt[~mask] != 0).any()):
            raise ValueError("padding must be a trailing suffix with zero dt")
        # Batch all network evaluations over time. Only the causal relaxation
        # recurrence needs a time loop; tiny per-step GPU MLP calls are costly.
        banks = self._banks(x)
        equilibrium = self.encoder(banks)
        if state is None:
            if not (dt[:, 0] >= 0).all() or not (dt[:, 1:][mask[:, 1:]] > 0).all():
                raise ValueError("only an initial steady sample may have dt=0")
            state = equilibrium[:, 0]
        else:
            state = self._state(state, x[:, 0])
            if not (dt[mask] > 0).all():
                raise ValueError("continuation intervals must be positive")
        gains = -torch.expm1(-dt[:, :, None, None] / self.tau_s[None, None, None, :])
        history = []
        for index in range(x.shape[1]):
            state = state + gains[:, index] * (equilibrium[:, index] - state)
            history.append(state)
        latent = torch.stack(history, 1)
        correction = (self.decoder(torch.cat((banks, latent), -1))
                      - self.decoder(torch.cat((banks, equilibrium), -1)))
        correction = correction * self.output_range
        correction = torch.stack(tuple(_rotate_pair(correction[:, :, j], -j)
                                       for j in range(4)), 2).mean(2)
        baseline = self._baseline_force(x.reshape(-1, 12)).reshape(*x.shape[:2], 2)
        return baseline + self._static_force(banks) + correction, state

    def forward(self, x: Tensor, dt: Tensor | float,
                state: Tensor | None = None,
                mask: Tensor | None = None) -> tuple[Tensor, Tensor]:
        """Differentiable training entry point with sequence prediction semantics.

        Arguments and return values match ``predict_sequence`` exactly.
        """
        return self.predict_sequence(x, dt, state, mask)

    @classmethod
    def from_baseline_package(cls, path: str | Path, **kwargs) -> "ThermalMemoryMLP":
        """Construct from a digest-validated pickle-free M35 baseline package.

        Additional keyword arguments are forwarded to the memory constructor.
        The baseline network and scalers are loaded without legacy pickle files.
        """
        package = open_model_package(path)
        metadata = json.loads(package.metadata.read_text(encoding="utf-8"))
        if metadata.get("model_type") != "albnn_mlp":
            raise ValueError("baseline package must contain an albnn_mlp")
        checkpoint = torch.load(package.model, map_location="cpu", weights_only=True)
        baseline = net_from_checkpoint(checkpoint)
        baseline.load_state_dict(checkpoint["model_state_dict"])
        return cls(baseline, load_scaler(package.input_scaler),
                   load_scaler(package.output_scaler), **kwargs)


def _baseline_spec(net: Net) -> dict[str, Any]:
    return {"architecture": [net.layers[0].in_features,
                             *(layer.out_features for layer in net.layers)],
            "activation": net.activation, "sine_omega0": net.sine_omega0,
            "use_layer_norm": net.use_layer_norm}


def save_thermal_memory_package(model: ThermalMemoryMLP, path: str | Path,
                                metadata: Mapping[str, Any] | None = None):
    """Save a self-contained memory model with hashes, NPZ scalers and safe weights.

    The destination must be absent or empty. Existing stateless package loading
    remains unchanged and rejects this separate model type. The model's device,
    training mode and caller-held state are not changed by saving.
    """
    config = {"hidden_size": model.hidden_size, "tau_min_s": model.tau_min_s,
              "tau_max_s": model.tau_max_s, "validate_domain": model.validate_domain,
              "static_correction": model.static_correction}
    payload = dict(metadata or {})
    reserved = {"model_type": MODEL_TYPE, "input_cols": list(ALBNN_BASE_INPUT_COLS),
                "output_cols": ["fx", "fy"], "state_shape": [4, model.hidden_size],
                "time_unit": "second", "memory_config": config}
    for key, value in reserved.items():
        if key in payload and payload[key] != value:
            raise ValueError(f"metadata conflicts with memory contract: {key}")
    payload.update(reserved)
    checkpoint = {"schema": CHECKPOINT_SCHEMA, "config": config,
                  "baseline": _baseline_spec(model.baseline),
                  "model_state_dict": {key: value.detach().cpu()
                                       for key, value in model.state_dict().items()}}
    with tempfile.TemporaryDirectory(prefix="alb-memory-package-") as directory:
        weights = Path(directory) / "weights.pt"
        torch.save(checkpoint, weights)
        return create_model_package(path, checkpoint=weights,
                                    input_scaler=model.input_scaler,
                                    output_scaler=model.output_scaler, metadata=payload)


def load_thermal_memory_package(path: str | Path, *, device: str | torch.device = "cpu") -> ThermalMemoryMLP:
    """Load an independent memory model using digest checks and weights_only.

    No persistent latent state is loaded. Call ``initialize`` for a steady start
    or pass an explicitly validated saved state to a prediction method.
    """
    package = open_model_package(path)
    metadata = json.loads(package.metadata.read_text(encoding="utf-8"))
    if metadata.get("model_type") != MODEL_TYPE:
        raise ValueError("package does not contain an albnn_thermal_memory_mlp")
    checkpoint = torch.load(package.model, map_location="cpu", weights_only=True)
    if checkpoint.get("schema") != CHECKPOINT_SCHEMA:
        raise ValueError("unsupported thermal memory checkpoint schema")
    if (metadata.get("memory_config") != checkpoint.get("config")
            or metadata.get("input_cols") != list(ALBNN_BASE_INPUT_COLS)
            or metadata.get("output_cols") != ["fx", "fy"]
            or metadata.get("time_unit") != "second"):
        raise ValueError("memory metadata does not match the checkpoint contract")
    model = ThermalMemoryMLP(net_from_checkpoint(checkpoint["baseline"]),
                             load_scaler(package.input_scaler),
                             load_scaler(package.output_scaler), **checkpoint["config"])
    if metadata.get("state_shape") != [4, model.hidden_size]:
        raise ValueError("memory metadata state shape does not match model")
    model.to(dtype=checkpoint["model_state_dict"]["raw_tau"].dtype)
    model.load_state_dict(checkpoint["model_state_dict"], strict=True)
    if any(not torch.isfinite(value).all() for value in model.state_dict().values()):
        raise ValueError("memory checkpoint contains non-finite parameters")
    return model.to(device).eval()


def rebuild_m35_baseline_package(model_dir: str | Path, destination: str | Path,
                                 *, train_csv: str | Path | None = None,
                                 parity_tolerance: float = 5e-6) -> dict[str, Any]:
    """Rebuild M35 scalers from its original training CSV without unpickling.

    Original training values were converted to float32 before fitting the
    SelectiveMinMaxScaler. Repeating that step reconstructs its original extrema.
    The weights are loaded with ``weights_only=True`` and all frozen validation
    predictions must agree before a new package is written. Source files are
    never overwritten. Returns an audit record including the new package path.
    """
    import pandas as pd

    if not np.isfinite(parity_tolerance) or parity_tolerance <= 0:
        raise ValueError("parity_tolerance must be finite and positive")
    source = Path(model_dir).resolve()
    config = json.loads((source / "resolved_training_config.json").read_text(encoding="utf-8"))
    metadata = json.loads((source / "metadata.json").read_text(encoding="utf-8"))
    if (config["data"]["input_cols"] != list(ALBNN_BASE_INPUT_COLS)
            or config["data"]["target_cols"] != ["fx", "fy"]):
        raise ValueError("source does not use the M35 input/output contract")
    data_path = Path(train_csv) if train_csv is not None else Path(config["data"]["train_csv"])
    if not data_path.is_absolute():
        data_path = source.parent.parent / data_path
    columns = list(ALBNN_BASE_INPUT_COLS)
    frame = pd.read_csv(data_path)
    if len(frame) != metadata["n_samples"] or not np.isfinite(frame[columns + ["fx", "fy"]]).all().all():
        raise ValueError("original training rows are incomplete or non-finite")
    sx = SelectiveMinMaxScaler().fit(frame[columns].astype(np.float32))
    sy = SelectiveMinMaxScaler().fit(frame[["fx", "fy"]].astype(np.float32))
    checkpoint_path = source / "package_v0_2" / "model.pt"
    if not checkpoint_path.is_file():
        checkpoint_path = source / "best_albnn.pth"
    checkpoint = torch.load(checkpoint_path, map_location="cpu", weights_only=True)
    baseline = net_from_checkpoint(checkpoint)
    baseline.load_state_dict(checkpoint["model_state_dict"])
    baseline.eval()
    validation = pd.read_csv(source / "validation_predictions.csv")
    with torch.inference_mode():
        tensor = torch.tensor(sx.transform(validation[columns]), dtype=torch.float32)
        predicted = sy.inverse_transform(baseline(tensor).numpy())
    expected = validation[["pred_fx", "pred_fy"]].to_numpy()
    maximum = float(np.max(np.abs(predicted - expected)))
    if not np.isfinite(maximum) or maximum > parity_tolerance:
        raise ValueError(f"baseline prediction parity failed: {maximum} > {parity_tolerance}")
    audit = {"source_model": str(source), "training_csv": str(data_path.resolve()),
             "scaler_reconstruction": "training_csv_float32_selective_minmax01",
             "unpickled_scalers": False, "validation_rows": len(validation),
             "maximum_absolute_prediction_difference": maximum,
             "parity_tolerance": parity_tolerance, "package": str(Path(destination).resolve())}
    metadata.pop("schema", None)
    metadata["model_type"] = "albnn_mlp"
    metadata["baseline_reconstruction"] = audit
    create_model_package(destination, checkpoint=checkpoint_path,
                         input_scaler=sx, output_scaler=sy, metadata=metadata)
    return audit


__all__ = ["ThermalMemoryMLP", "save_thermal_memory_package",
           "load_thermal_memory_package", "rebuild_m35_baseline_package"]
