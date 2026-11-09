"""Gate trajectory data, train a frozen-baseline memory model, and audit it.

Trajectories retain physical seconds and full history. Splits are assigned to
whole groups before loading; independent test predictions are made only after
validation selects the final checkpoint. All outputs are atomically published.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import torch


INPUT_COLUMNS = (
    "ex", "ey", "vx", "vy", "sx", "sy", "lambda_value",
    "beta_nondim", "lr", "cq0", "cq1", "cq2",
)
TRAINING_DEFAULTS = {
    "device": "cuda", "seed": 230923, "batch_size": 8,
    "chunk_steps": 128, "max_epochs": 5000, "validation_interval": 5,
    "early_stopping_checks": 100, "learning_rate": 5e-4,
    "weight_decay": 1e-5, "gradient_clip": 1.0,
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _save_torch(path: Path, value: Any) -> None:
    temporary = path.with_name(path.name + ".tmp")
    torch.save(value, temporary)
    temporary.replace(path)


@dataclass(frozen=True)
class Trajectory:
    """One immutable group member with end-of-interval inputs and forces.

    ``time_s`` includes the steady initial point. ``dt_s[0]`` is zero and
    later entries are positive. Arrays use float64 for audits and are cast to
    float32 only when constructing training batches. Optional
    ``quasisteady_force`` contains a matched thermal-inertia-off force history,
    with exactly the same inputs, times, physical family and initial fields.
    The experiment loader must verify that provenance before constructing it.
    These labels supervise the steady head and the transient-minus-steady
    memory increment separately; they are never inference inputs.
    """

    trajectory_id: str
    split: str
    group_id: str
    time_s: np.ndarray
    x: np.ndarray
    force: np.ndarray
    metadata: dict[str, Any]
    quasisteady_force: np.ndarray | None = None

    @property
    def dt_s(self) -> np.ndarray:
        return np.diff(self.time_s, prepend=self.time_s[0])


class DatasetGateError(ValueError):
    """Reject a dataset before any model fitting occurs."""


def load_trajectories(
    data_root: str | Path,
    *,
    require_splits: bool = True,
    expected_physical_source_hash: str | None = None,
) -> tuple[list[Trajectory], dict[str, Any]]:
    """Read complete hashed trajectories and enforce the M35 data contract.

    Incomplete artifacts are retained on disk and reported as excluded. An
    artifact claiming completion must pass every gate; malformed complete
    records, mixed physics, or group leakage abort training. No force-based
    sampling filter is introduced.
    """
    from ALB.surrogate.thermal_memory import FIXED_PARAMETERS, LAMBDA_PER_HZ

    root = Path(data_root)
    if not (root / "manifest.json").is_file():
        raise DatasetGateError("Dataset manifest.json is required")
    manifest = _json(root / "manifest.json")
    records: list[Trajectory] = []
    excluded: list[dict[str, str]] = []
    group_splits: dict[str, str] = {}
    full_inputs: dict[str, str] = {}
    physical_hashes: set[str] = set()
    fixed_parameters: np.ndarray | None = None
    fingerprints: list[str] = []
    for sidecar in sorted((root / "trajectories").glob("*.json")):
        meta = _json(sidecar)
        identifier = str(meta.get("trajectory_id", sidecar.stem))
        npz = sidecar.with_suffix(".npz")
        if meta.get("complete") is not True or not npz.is_file():
            excluded.append({"trajectory_id": identifier, "reason": "incomplete"})
            continue
        if meta.get("converged") is not True:
            excluded.append({"trajectory_id": identifier, "reason": "not_converged"})
            continue
        if identifier != sidecar.stem:
            raise DatasetGateError(f"{identifier}: filename identity mismatch")
        split = str(meta.get("split", ""))
        split = "validation" if split in {"valid", "val"} else split
        if split not in {"train", "validation", "test", "audit", "pilot"}:
            raise DatasetGateError(f"{identifier}: invalid split {split!r}")
        group = str(meta.get("group_id", meta.get("base_id", "")))
        if not group:
            raise DatasetGateError(f"{identifier}: missing group identity")
        if group in group_splits and group_splits[group] != split:
            raise DatasetGateError(f"{identifier}: group leakage for {group}")
        group_splits[group] = split
        actual_hash = _sha256(npz)
        if meta.get("file_sha256") != actual_hash:
            raise DatasetGateError(f"{identifier}: NPZ hash mismatch")
        source_hash = str(meta.get("physical_source_sha256", meta.get("physical_source_hash", "")))
        if "physical_source_sha256" in meta and "physical_source_hash" in meta \
                and meta["physical_source_sha256"] != meta["physical_source_hash"]:
            raise DatasetGateError(f"{identifier}: conflicting physical source hash fields")
        if not source_hash:
            raise DatasetGateError(f"{identifier}: missing physical source hash")
        if expected_physical_source_hash and source_hash != expected_physical_source_hash:
            raise DatasetGateError(f"{identifier}: physical source mismatch")
        physical_hashes.add(source_hash)
        if meta.get("initialization") != "steady_first_input":
            raise DatasetGateError(f"{identifier}: unsupported initial thermal state")
        with np.load(npz, allow_pickle=False) as archive:
            for key in archive.files:
                diagnostic = np.asarray(archive[key])
                if np.issubdtype(diagnostic.dtype, np.number) and not np.isfinite(diagnostic).all():
                    raise DatasetGateError(f"{identifier}: nonfinite array {key}")
            time_s = np.asarray(archive["time_s"], dtype=np.float64)
            x = np.asarray(archive["x"], dtype=np.float64)
            force = np.asarray(archive["force_nondim"], dtype=np.float64)
            if meta.get("schema") == "alb.thermal-memory-trajectory.v1" and "sample_converged" not in archive:
                raise DatasetGateError(f"{identifier}: per-sample convergence evidence missing")
            for key in ("converged", "sample_converged"):
                if key in archive and (np.asarray(archive[key]).dtype != np.dtype(bool)
                                       or np.asarray(archive[key]).shape != time_s.shape
                                       or not np.asarray(archive[key]).all()):
                    raise DatasetGateError(f"{identifier}: unconverged sample")
            if "pad_transient" in archive:
                transient = np.asarray(archive["pad_transient"])
                if transient.shape[0] != len(time_s) or transient[0].any() or not transient[1:].all():
                    raise DatasetGateError(f"{identifier}: physical thermal history was reset")
        count = time_s.size
        if time_s.shape != (count,) or count < 2:
            raise DatasetGateError(f"{identifier}: invalid time shape")
        if x.shape != (count, 12) or force.shape != (count, 2):
            raise DatasetGateError(f"{identifier}: invalid input/output shape")
        if meta.get("n_samples") != count:
            raise DatasetGateError(f"{identifier}: sample count mismatch")
        if not all(np.isfinite(a).all() for a in (time_s, x, force)):
            raise DatasetGateError(f"{identifier}: nonfinite data")
        if time_s[0] < 0 or not np.all(np.diff(time_s) > 0):
            raise DatasetGateError(f"{identifier}: time must increase strictly")
        spin = float(meta.get("spin_frequency_hz", math.nan))
        if not 1 <= spin <= 200:
            raise DatasetGateError(f"{identifier}: shaft frequency outside M35 domain")
        if not np.allclose(x[:, 6], spin * LAMBDA_PER_HZ, rtol=1e-6, atol=1e-10):
            raise DatasetGateError(f"{identifier}: shaft frequency and bearing number disagree")
        if not np.allclose(x[:, 7:], FIXED_PARAMETERS, rtol=1e-6, atol=1e-10):
            raise DatasetGateError(f"{identifier}: physical family differs from M35")
        if (
            np.any(np.linalg.norm(x[:, :2], axis=1) >= 0.85)
            or np.any(np.linalg.norm(x[:, 2:4], axis=1) >= 0.4)
            or np.any(np.sum(x[:, :2] * x[:, 2:4], axis=1) >= 0.195)
            or np.any(np.abs(x[:, 4:6]) > 0.6 + 1e-12)
        ):
            raise DatasetGateError(f"{identifier}: input outside M35 motion/spool domain")
        if not np.allclose(x[:, 6:], x[0, 6:], rtol=1e-10, atol=1e-12):
            raise DatasetGateError(f"{identifier}: physical parameters vary within trajectory")
        if fixed_parameters is None:
            fixed_parameters = x[0, 7:].copy()
        elif not np.allclose(x[:, 7:], fixed_parameters, rtol=1e-10, atol=1e-12):
            raise DatasetGateError(f"{identifier}: fixed-family parameters changed")
        signature = hashlib.sha256(x.tobytes() + time_s.tobytes()).hexdigest()
        if signature in full_inputs and full_inputs[signature] != split:
            raise DatasetGateError(f"{identifier}: exact trajectory leakage")
        full_inputs[signature] = split
        fingerprints.append(_sha256(sidecar) + actual_hash)
        records.append(Trajectory(identifier, split, group, time_s, x, force, meta))
    if len(physical_hashes) > 1:
        raise DatasetGateError("Mixed physical source configurations")
    counts = {split: sum(t.split == split for t in records) for split in
              ("train", "validation", "test", "audit", "pilot")}
    if require_splits and not all(counts[s] for s in ("train", "validation", "test")):
        raise DatasetGateError("Nonempty train, validation, and independent test splits required")
    production_count = sum(counts[s] for s in ("train", "validation", "test"))
    summary = {
        "status": "passed", "counts": counts, "production_trajectories": production_count,
        "candidate_scale_insufficient": production_count < 192, "excluded": excluded,
        "group_leakage": 0, "exact_trajectory_leakage": 0,
        "samples": sum(len(t.time_s) for t in records),
        "physical_source_hash": next(iter(physical_hashes), None),
        "dataset_fingerprint": hashlib.sha256(
            (_sha256(root / "manifest.json") + "".join(fingerprints)).encode()
        ).hexdigest(),
        "manifest_schema": manifest.get("schema"),
    }
    return records, summary


def trajectory_time_mse(
    prediction: torch.Tensor,
    target: torch.Tensor,
    dt_s: torch.Tensor,
    output_range: torch.Tensor,
    *,
    full_duration_s: torch.Tensor | None = None,
) -> torch.Tensor:
    """Return equal-trajectory MSE in the frozen M35 output-scale space.

    Right-interval quadrature excludes the equilibrium initial point. Supplying
    full durations makes losses from disjoint truncated chunks add to the full
    trajectory objective rather than overweighting short final chunks.
    """
    if prediction.shape != target.shape or prediction.ndim != 3:
        raise ValueError("prediction and target must have equal [batch,time,2] shapes")
    if dt_s.shape != prediction.shape[:2]:
        raise ValueError("dt_s must have shape [batch,time]")
    if torch.any(dt_s < 0) or not torch.all(torch.isfinite(dt_s)):
        raise ValueError("dt_s must be finite and nonnegative")
    duration = dt_s.sum(dim=1) if full_duration_s is None else full_duration_s
    if torch.any(duration <= 0) or torch.any(output_range <= 0):
        raise ValueError("durations and output ranges must be positive")
    error = ((prediction - target) / output_range).square().mean(dim=-1)
    return ((error * dt_s).sum(dim=1) / duration).mean()


def regression_metrics(reference: np.ndarray, prediction: np.ndarray) -> dict[str, Any]:
    """Calculate force-component and energy-normalized errors in raw units."""
    reference = np.asarray(reference, dtype=np.float64)
    prediction = np.asarray(prediction, dtype=np.float64)
    if reference.shape != prediction.shape or reference.ndim != 2 or reference.shape[1] != 2:
        raise ValueError("force arrays must share shape [N,2]")
    if not np.isfinite(reference).all() or not np.isfinite(prediction).all():
        raise ValueError("metrics require finite force arrays")
    error = prediction - reference
    squared = np.sum(error ** 2, axis=0)
    centered = np.sum((reference - reference.mean(axis=0)) ** 2, axis=0)
    r2 = [float(1 - s / c) if c > 0 else (1.0 if s == 0 else None)
          for s, c in zip(squared, centered)]
    energy = float(np.sum(reference ** 2))
    sse = float(squared.sum())
    return {
        "n": len(reference), "r2": r2,
        "bias": error.mean(axis=0).tolist(), "mae": np.mean(np.abs(error), axis=0).tolist(),
        "rmse": np.sqrt(np.mean(error ** 2, axis=0)).tolist(),
        "max_abs": float(np.max(np.abs(error))), "sse": sse,
        "reference_energy": energy,
        "force_nrmse": math.sqrt(sse / energy) if energy > 0 else (0.0 if sse == 0 else None),
    }


def _batch(records: list[Trajectory], device: torch.device) -> tuple[torch.Tensor, ...]:
    length = max(len(t.time_s) for t in records)
    x = np.zeros((len(records), length, 12), dtype=np.float32)
    y = np.zeros((len(records), length, 2), dtype=np.float32)
    dt = np.zeros((len(records), length), dtype=np.float32)
    mask = np.zeros((len(records), length), dtype=bool)
    for index, trajectory in enumerate(records):
        count = len(trajectory.time_s)
        x[index, :count] = trajectory.x
        x[index, count:] = trajectory.x[-1]
        y[index, :count] = trajectory.force
        y[index, count:] = trajectory.force[-1]
        dt[index, :count] = trajectory.dt_s
        mask[index, :count] = True
    return tuple(torch.as_tensor(value, device=device) for value in (x, y, dt, mask))


def _batches(records: list[Trajectory], size: int) -> Iterable[list[Trajectory]]:
    for start in range(0, len(records), size):
        yield records[start:start + size]


def _paired_supervision_loss(
    model: Any, records: list[Trajectory], x: torch.Tensor,
    prediction: torch.Tensor, target: torch.Tensor, dt: torch.Tensor,
    durations: torch.Tensor, *, start: int, memory_weight: float,
    steady_weight: float,
) -> torch.Tensor:
    """Add paired-label losses without letting static bias imitate memory.

    Each paired member has the same quadrature and population denominator as
    the ordinary trajectory loss, even in mixed batches or partial chunks.
    Subtracting ``steady_force`` from the full prediction cancels the static
    branch in both the value and its gradient. Only the separate steady loss
    supervises that branch. All labels must already have passed pair checks.
    """
    indices = [i for i, record in enumerate(records) if record.quasisteady_force is not None]
    if not indices or not (memory_weight or steady_weight):
        return prediction.new_zeros(())
    quasi = []
    for index in indices:
        values = records[index].quasisteady_force
        positions = np.minimum(np.arange(start, start + x.shape[1]), len(values) - 1)
        quasi.append(values[positions])
    quasi = torch.as_tensor(np.stack(quasi), device=x.device, dtype=x.dtype)
    steady = model.steady_force(x[indices].reshape(-1, 12)).reshape(len(indices), x.shape[1], 2)
    loss = prediction.new_zeros(())
    if memory_weight:
        loss = loss + memory_weight * trajectory_time_mse(
            prediction[indices] - steady, target[indices] - quasi,
            dt[indices], model.output_range, full_duration_s=durations[indices],
        )
    if steady_weight:
        loss = loss + steady_weight * trajectory_time_mse(
            steady, quasi, dt[indices], model.output_range,
            full_duration_s=durations[indices],
        )
    return loss * len(indices) / len(records)


def _predict(model: Any, trajectory: Trajectory, device: torch.device) -> np.ndarray:
    x, _, dt, mask = _batch([trajectory], device)
    with torch.inference_mode():
        prediction, _ = model.predict_sequence(x, dt, mask=mask)
    return prediction[0].cpu().numpy().astype(np.float64)


def _baseline(model: Any, x: np.ndarray, device: torch.device) -> np.ndarray:
    with torch.inference_mode():
        force = model.baseline_force(torch.as_tensor(x, dtype=torch.float32, device=device))
    return force.cpu().numpy().astype(np.float64)


def _validation_loss(model: Any, records: list[Trajectory], device: torch.device,
                     batch_size: int, initial_loss_weight: float = 0.0) -> float:
    model.eval()
    total = 0.0
    # Scripted recurrent graphs reused after backward need ordinary tensors.
    # no_grad preserves validation semantics without inference-only tensor state.
    with torch.no_grad():
        for batch in _batches(records, batch_size):
            x, y, dt, mask = _batch(batch, device)
            prediction, _ = model.predict_sequence(x, dt, mask=mask)
            loss = trajectory_time_mse(prediction, y, dt, model.output_range)
            if initial_loss_weight:
                loss = loss + initial_loss_weight * (
                    (prediction[:, 0] - y[:, 0]) / model.output_range
                ).square().mean(dim=-1).mean()
            total += float(loss) * len(batch)
    return total / len(records)


def _criterion(passed: bool, **details: Any) -> dict[str, Any]:
    return {"status": "passed" if passed else "failed", **details}


def _missing(reason: str) -> dict[str, Any]:
    return {"status": "not_evaluated", "reason": reason}


def _steady_audit(model: Any, csv_path: str | None, device: torch.device) -> dict[str, Any]:
    if not csv_path or not Path(csv_path).is_file():
        return _missing("M35 original 11303-point validation CSV unavailable")
    import pandas as pd

    frame = pd.read_csv(csv_path)
    if len(frame) != 11303:
        return _criterion(False, reason="Original validation set must have exactly 11303 rows",
                          actual_rows=len(frame))
    x = frame[list(INPUT_COLUMNS)].to_numpy(dtype=np.float32)
    target = frame[["fx", "fy"]].to_numpy(dtype=np.float64)
    predictions, baselines = [], []
    with torch.inference_mode():
        for start in range(0, len(x), 512):
            tensor = torch.as_tensor(x[start:start + 512], device=device)
            equilibrium = model.initialize(tensor)
            prediction, _ = model.predict_step(tensor, 1e-3, equilibrium)
            predictions.append(prediction.cpu().numpy())
            baselines.append(model.baseline_force(tensor).cpu().numpy())
    prediction, baseline = np.concatenate(predictions), np.concatenate(baselines)
    difference = float(np.max(np.abs(prediction - baseline)))
    return _criterion(difference <= 5e-6, max_abs_difference=difference, threshold=5e-6,
                      baseline_metrics=regression_metrics(target, baseline),
                      memory_metrics=regression_metrics(target, prediction),
                      csv_sha256=_sha256(Path(csv_path)))


def _time_step_audit(model: Any, root: Path, trajectories: dict[str, Trajectory],
                     device: torch.device) -> dict[str, Any]:
    manifest_path = root / "audits" / "timestep_manifest.json"
    if not manifest_path.is_file():
        return _missing("Physical 128/256-point audit manifest unavailable")
    cases = []
    for case in _json(manifest_path).get("cases", []):
        coarse = trajectories.get(case["coarse_id"])
        fine = trajectories.get(case["fine_id"])
        if coarse is None or fine is None:
            cases.append({"case_id": case["case_id"], **_missing("Incomplete physical pair")})
            continue
        if coarse.group_id != fine.group_id:
            raise DatasetGateError("Time-step pair must belong to one group")
        if coarse.metadata.get("points_per_cycle") != 128 or fine.metadata.get("points_per_cycle") != 256:
            cases.append({"case_id": case["case_id"], **_criterion(
                False, reason="Acceptance requires the original 128/256-point pair")})
            continue
        indices = np.searchsorted(fine.time_s, coarse.time_s - 1e-12)
        if np.any(indices >= len(fine.time_s)) or not np.allclose(
            fine.time_s[indices], coarse.time_s, rtol=1e-8, atol=1e-11
        ) or not np.allclose(fine.x[indices], coarse.x, rtol=1e-7, atol=1e-8):
            cases.append({"case_id": case["case_id"], **_missing("Physical grids do not align")})
            continue
        physical = regression_metrics(fine.force[indices], coarse.force)["force_nrmse"]
        prediction_coarse = _predict(model, coarse, device)
        prediction_fine = _predict(model, fine, device)
        # Use physical reference energy for both differences, avoiding a biased
        # model force magnitude artificially improving the step-consistency score.
        energy = float(np.sum(fine.force[indices] ** 2))
        difference = float(np.sum((prediction_coarse - prediction_fine[indices]) ** 2))
        proxy = math.sqrt(difference / energy) if energy > 0 else None
        passed = (physical is not None and proxy is not None and physical <= 0.005
                  and proxy <= 0.01 and proxy <= physical + 0.005)
        cases.append({"case_id": case["case_id"], **_criterion(
            passed, physical_nrmse=physical, proxy_nrmse=proxy)})
    complete = len({c["case_id"] for c in cases}) >= 8 and all(c["status"] != "not_evaluated" for c in cases)
    return {"status": ("passed" if all(c["status"] == "passed" for c in cases) else "failed")
            if complete else "not_evaluated", "cases": cases, "required_cases": 8}


def identify_trajectory_kc(
    positive: Trajectory, negative: Trajectory, positive_force: np.ndarray,
    negative_force: np.ndarray, *, frequency_hz: float, discard_cycles: int,
    points_per_cycle: int,
) -> dict[str, np.ndarray]:
    """Use ALB's retained positive/reverse complex-orbit coefficient method.

    Time includes an endpoint, removed here to obtain coherent whole-cycle FFT
    samples. Force sign follows ``BearingAnalysis.dynamic_coefficients``.
    Coordinates and forces are nondimensional; relative K/C comparisons are
    unchanged when identical dimensional scales are applied to both models.
    """
    from ALB.core.numerics.identification import recognize_kc

    if positive.time_s.shape != negative.time_s.shape or not np.allclose(
        positive.time_s, negative.time_s, rtol=1e-9, atol=1e-12
    ):
        raise ValueError("KC orbit grids must match")
    start = discard_cycles * points_per_cycle
    stop = len(positive.time_s) - 1
    count = stop - start
    if count < points_per_cycle or count % points_per_cycle:
        raise ValueError("KC requires complete cycles after the discarded transient")
    window = slice(start, stop)
    t = positive.time_s[window]
    delta = np.diff(t)
    if not np.allclose(delta, delta[0], rtol=1e-7, atol=1e-12):
        raise ValueError("KC FFT requires a uniform grid")
    bins = np.fft.rfftfreq(len(t), float(delta[0]))
    if not np.isclose(bins[np.argmin(abs(bins - frequency_hz))], frequency_hz, rtol=1e-7):
        raise ValueError("KC frequency is not represented by the FFT grid")
    return recognize_kc(t, frequency_hz, positive.x[window, :2].T,
                        -positive_force[window].T, negative.x[window, :2].T,
                        -negative_force[window].T)


def _kc_audit(model: Any, root: Path, trajectories: dict[str, Trajectory],
               device: torch.device) -> dict[str, Any]:
    path = root / "audits" / "kc_manifest.json"
    if not path.is_file():
        return _missing("Three-case transient KC reference manifest unavailable")
    cases = []
    for case in _json(path).get("cases", []):
        positive = trajectories.get(case["positive_id"])
        negative = trajectories.get(case["negative_id"])
        if positive is None or negative is None:
            cases.append({"case_id": case["case_id"], **_missing("Incomplete forward/reverse orbit")})
            continue
        try:
            kwargs = {key: case[key] for key in
                      ("frequency_hz", "discard_cycles", "points_per_cycle")}
            reference = identify_trajectory_kc(positive, negative, positive.force, negative.force, **kwargs)
            prediction = identify_trajectory_kc(positive, negative, _predict(model, positive, device),
                                                _predict(model, negative, device), **kwargs)
            errors = {}
            for key in ("k", "c"):
                denominator = np.linalg.norm(reference[key])
                errors[key] = float(np.linalg.norm(prediction[key] - reference[key]) / denominator) \
                    if denominator > 0 else None
            passed = errors["k"] is not None and errors["c"] is not None \
                and errors["k"] <= 0.05 and errors["c"] <= 0.03
            cases.append({"case_id": case["case_id"], **_criterion(
                passed, relative_frobenius=errors,
                reference={key: reference[key].tolist() for key in ("k", "c")},
                prediction={key: prediction[key].tolist() for key in ("k", "c")})})
        except (ValueError, np.linalg.LinAlgError) as exc:
            cases.append({"case_id": case["case_id"], **_missing(str(exc))})
    complete = len(cases) == 3 and all(c["status"] != "not_evaluated" for c in cases)
    return {"status": ("passed" if all(c["status"] == "passed" for c in cases) else "failed")
            if complete else "not_evaluated", "cases": cases, "required_cases": 3}


def _state_audit(model: Any, example: Trajectory, device: torch.device) -> dict[str, Any]:
    """Check the trained candidate's time composition, reset and C4 behavior."""
    from ALB.surrogate.thermal_memory import _rotate_inputs, _rotate_pair

    x = torch.as_tensor(example.x[[0, -1]], dtype=torch.float32, device=device)
    dt = max(float(np.median(example.dt_s[1:])), 1e-6)
    with torch.inference_mode():
        initial = model.initialize(x[:1])
        original = initial.clone()
        full_force, full_state = model.predict_step(x[1:], dt, initial)
        _, half_state = model.predict_step(x[1:], dt / 2, initial)
        half_force, half_state = model.predict_step(x[1:], dt / 2, half_state)
        equilibrium_force, equilibrium_state = model.predict_step(x[:1], dt, initial)
        baseline = model.baseline_force(x[:1])
        sequence = x.unsqueeze(0)
        interval = torch.tensor([0.0, dt], dtype=torch.float32, device=device)
        force, state = model.predict_sequence(sequence, interval)
        rotated_force, rotated_state = model.predict_sequence(_rotate_inputs(sequence, 1), interval)
        baseline_sequence = model.baseline_force(sequence.reshape(-1, 12)).reshape_as(force)
        rotated_baseline = model.baseline_force(_rotate_inputs(sequence, 1).reshape(-1, 12)).reshape_as(force)
        correction_error = ((rotated_force - rotated_baseline)
                            - _rotate_pair(force - baseline_sequence, 1)).abs()
        off_axis = (sequence[..., :2].abs() > 1e-7).all(-1)
        total_error = (rotated_force - _rotate_pair(force, 1)).abs()
        boundary = x[:1].repeat(2, 1)
        boundary[:, :6] = torch.tensor([[0., 0., .2, .1, .3, -.2],
                                       [0., .2, .2, .1, .3, -.2]], device=device)
        boundary_baseline = model.baseline_force(boundary)
        boundary_rotated = model.baseline_force(_rotate_inputs(boundary, 1))
        boundary_error = (boundary_rotated - _rotate_pair(boundary_baseline, 1)).abs().amax(dim=1)
        boundary_sequence = torch.stack((x[:1].repeat(2, 1), boundary), dim=1)
        boundary_force, _ = model.predict_sequence(boundary_sequence, interval)
        boundary_force_rotated, _ = model.predict_sequence(_rotate_inputs(boundary_sequence, 1), interval)
        boundary_total_error = (boundary_force_rotated[:, -1]
                                - _rotate_pair(boundary_force[:, -1], 1)).abs().amax(dim=1)
        boundary_correction_error = ((boundary_force_rotated[:, -1] - boundary_rotated)
                                     - _rotate_pair(boundary_force[:, -1] - boundary_baseline, 1)).abs().amax(dim=1)
        recovered_force, recovered_state = model.predict_step(
            x[1:], 30 * float(model.tau_s.max()), initial)
        recovered_baseline = model.baseline_force(x[1:])
        values = {
            "semigroup_state_max_abs": float((full_state - half_state).abs().max()),
            "semigroup_force_max_abs": float((full_force - half_force).abs().max()),
            "steady_force_max_abs": float((equilibrium_force - baseline).abs().max()),
            "steady_state_max_abs": float((equilibrium_state - initial).abs().max()),
            "reset_max_abs": float((model.reset(x[:1]) - initial).abs().max()),
            "caller_state_mutation_max_abs": float((initial - original).abs().max()),
            "c4_force_max_abs": float(total_error[off_axis].max()) if off_axis.any() else 0.0,
            "c4_correction_max_abs": float(correction_error.max()),
            "c4_boundary_total_max_abs": float(boundary_total_error.max()),
            "c4_boundary_correction_max_abs": float(boundary_correction_error.max()),
            "c4_state_max_abs": float((rotated_state - torch.roll(state, -1, dims=1)).abs().max()),
            "constant_input_recovery_max_abs": float((recovered_force - recovered_baseline).abs().max()),
            "state_max_abs": float(recovered_state.abs().max()),
            "positive_time_constants": bool((model.tau_s > 0).all()),
        }
    errors = [value for key, value in values.items() if key.endswith("max_abs") and key != "state_max_abs"]
    return _criterion(all(value <= 5e-6 for value in errors) and values["state_max_abs"] <= 1 + 1e-6
                      and values["positive_time_constants"], **values, tolerance=5e-6,
                      baseline_c4_boundary_limitation={
                          "origin_force_max_abs": float(boundary_error[0]),
                          "axis_force_max_abs": float(boundary_error[1]),
                          "origin_total_force_max_abs": float(boundary_total_error[0]),
                          "axis_total_force_max_abs": float(boundary_total_error[1]),
                          "origin_correction_max_abs": float(boundary_correction_error[0]),
                          "axis_correction_max_abs": float(boundary_correction_error[1]),
                          "explanation": "Frozen legacy quadrant selection is not C4-equivariant on axes; total-force failure remains a hard acceptance failure",
                      })


def evaluate_acceptance(
    model: Any, records: list[Trajectory], *, data_root: str | Path,
    device: torch.device, steady_validation_csv: str | None = None,
) -> dict[str, Any]:
    """Run the independent force, memory-benefit, steady, and physics audits."""
    model.eval()
    tests = [t for t in records if t.split == "test"]
    rows, all_prediction, all_reference = [], [], []
    subset_baseline_sse = subset_memory_sse = 0.0
    identifiable = 0
    for trajectory in tests:
        prediction = _predict(model, trajectory, device)
        baseline = _baseline(model, trajectory.x, device)
        metrics = regression_metrics(trajectory.force, prediction)
        baseline_metrics = regression_metrics(trajectory.force, baseline)
        if baseline_metrics["force_nrmse"] is not None and baseline_metrics["force_nrmse"] >= 0.02:
            identifiable += 1
            subset_baseline_sse += baseline_metrics["sse"]
            subset_memory_sse += metrics["sse"]
        rows.append({"trajectory_id": trajectory.trajectory_id,
                     "memory": metrics, "baseline": baseline_metrics})
        all_prediction.append(prediction)
        all_reference.append(trajectory.force)
    if rows:
        overall = regression_metrics(np.concatenate(all_reference), np.concatenate(all_prediction))
        finite_scores = [r["memory"]["force_nrmse"] for r in rows
                         if r["memory"]["force_nrmse"] is not None]
        p95 = float(np.quantile(finite_scores, 0.95)) if len(finite_scores) == len(rows) else None
        force_pass = all(r is not None and r >= 0.995 for r in overall["r2"]) \
            and overall["force_nrmse"] is not None and overall["force_nrmse"] <= 0.03 \
            and p95 is not None and p95 <= 0.05
        force_report = _criterion(force_pass, overall=overall, trajectory_nrmse_p95=p95, trajectories=rows)
    else:
        force_report = _missing("No independent test trajectories")
    improvement = 1 - subset_memory_sse / subset_baseline_sse if subset_baseline_sse > 0 else None
    memory = _criterion(identifiable >= 10 and improvement is not None and improvement >= 0.20,
                        identifiable_trajectories=identifiable, required_trajectories=10,
                        relative_sse_improvement=improvement,
                        baseline_sse=subset_baseline_sse, memory_sse=subset_memory_sse)
    by_id = {t.trajectory_id: t for t in records}
    result = {
        "schema": "alb.thermal-memory-acceptance.v1",
        "steady_preservation": _steady_audit(model, steady_validation_csv, device),
        "independent_transient": force_report, "memory_benefit": memory,
        "time_step_consistency": _time_step_audit(model, Path(data_root), by_id, device),
        "kc": _kc_audit(model, Path(data_root), by_id, device),
        "state_correctness": _state_audit(model, tests[0], device) if tests else _missing("No state audit input"),
    }
    statuses = [value["status"] for value in result.values() if isinstance(value, dict)]
    result["status"] = "incomplete" if "not_evaluated" in statuses else \
        ("passed" if all(status == "passed" for status in statuses) else "failed")
    return result


def _report_chinese(report: dict[str, Any]) -> str:
    labels = {"steady_preservation": "M35 稳态保持", "independent_transient": "独立瞬态精度",
              "memory_benefit": "热记忆收益", "time_step_consistency": "时间步一致性", "kc": "三组 KC",
              "state_correctness": "状态正确性"}
    translated = {"passed": "通过", "failed": "未通过", "not_evaluated": "未完成评估", "incomplete": "验收不完整"}
    lines = ["# 热记忆 MLP 验收报告", "", f"总体结论：{translated[report['status']]}。", "",
             "仅使用验证集选择模型，独立测试集用于最终验收。未完成的物理审计不视为通过。", "",
             "| 项目 | 结论 |", "| --- | --- |"]
    lines.extend(f"| {name} | {translated[report[key]['status']]} |" for key, name in labels.items())
    transient = report["independent_transient"]
    if "overall" in transient:
        metric = transient["overall"]
        lines += ["", f"独立测试 R²：{metric['r2']}；整体力 NRMSE：{metric['force_nrmse']}；"
                  f"轨迹 NRMSE 的第 95 百分位：{transient['trajectory_nrmse_p95']}。"]
    memory = report["memory_benefit"]
    lines += ["", f"可辨识热记忆轨迹：{memory['identifiable_trajectories']} 条；"
              f"相对基线总平方误差改善：{memory['relative_sse_improvement']}。",
              "", "逐分量偏差、MAE、RMSE、绝对误差、KC 矩阵和缺失原因见 acceptance_report.json。", ""]
    if report.get("sampling_acceptance_gaps"):
        lines += ["采样阶段仍有未满足项：", ""]
        lines.extend(f"- {gap}" for gap in report["sampling_acceptance_gaps"])
        lines.append("")
    boundary = report.get("state_correctness", {}).get("baseline_c4_boundary_limitation")
    if boundary:
        lines += ["冻结 M35 在原点和坐标轴处的象限选择存在旋转不一致。该行为为保持基线而保留；"
                  "总力的旋转误差仍计入硬性验收，不因记忆修正满足旋转一致性而豁免。",
                  f"原点总力差：{boundary['origin_total_force_max_abs']}；"
                  f"轴上总力差：{boundary['axis_total_force_max_abs']}（无量纲）。", ""]
    return "\n".join(lines)


def _write_prediction_example(output: Path) -> None:
    """Publish a runnable example with explicit, caller-owned thermal state."""
    script = '''"""Predict a steady-initialized trajectory with explicit thermal memory.

The input NPZ contains raw nondimensional x[N,12] and physical time_s[N].
This example does not represent a cold-start or changing-shaft-speed model.
"""
import argparse
from pathlib import Path
import numpy as np
import torch
from ALB.surrogate.thermal_memory import load_thermal_memory_package

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--trajectory", type=Path, required=True)
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
model = load_thermal_memory_package(Path(__file__).parent / "model_package")
with np.load(args.trajectory, allow_pickle=False) as data:
    x = torch.as_tensor(data["x"], dtype=torch.float32)
    time_s = np.asarray(data["time_s"], dtype=float)
if len(x) != len(time_s) or np.any(np.diff(time_s) <= 0):
    raise ValueError("Input samples and strictly increasing physical time must match")
with torch.inference_mode():
    state = model.reset(x[:1])
    force = [model.steady_force(x[:1])[0].numpy()]
    for index in range(1, len(x)):
        value, next_state = model.predict_step(x[index:index+1], float(time_s[index]-time_s[index-1]), state)
        # Commit only after the surrounding physical time step is accepted.
        state = next_state
        force.append(value[0].numpy())
np.savez(args.output, time_s=time_s, force_nondim=np.asarray(force))
'''
    (output / "prediction_example.py").write_text(script, encoding="utf-8")


def fit_thermal_memory(
    model: Any, records: list[Trajectory], output_dir: str | Path,
    *, training: dict[str, Any] | None = None, dataset_fingerprint: str,
    resume: bool = True,
) -> dict[str, Any]:
    """Fit one candidate with FP32 TBPTT and resumable epoch checkpoints.

    Gradients from chunks accumulate before each trajectory-batch update.
    States are carried and detached at chunk boundaries. Thus changing the
    final chunk length never changes a trajectory's loss weight. A restart
    resumes the last completed epoch, including optimizer and RNG state.

    Optional ``paired_memory_loss_weight`` and ``paired_steady_loss_weight``
    add supervision from training records' matched quasisteady labels. Both
    default to zero, preserving the existing objective and checkpoint identity.
    Validation still uses only held-out total force; no training pair or test
    label enters checkpoint selection. Pair bytes are included in the resume
    identity even when the caller's dataset fingerprint is unchanged.
    """
    options = {**TRAINING_DEFAULTS, **(training or {})}
    options.setdefault("initial_loss_weight", 0.0)
    for name in ("batch_size", "chunk_steps", "max_epochs", "validation_interval", "early_stopping_checks"):
        if not isinstance(options[name], int) or options[name] <= 0:
            raise ValueError(f"{name} must be a positive integer")
    if options["max_epochs"] > 5000:
        raise ValueError("The authorized training budget is at most 5000 epochs")
    if not math.isfinite(float(options["initial_loss_weight"])) or float(options["initial_loss_weight"]) < 0:
        raise ValueError("initial_loss_weight must be finite and nonnegative")
    pair_weights = [float(options.get(name, 0.0)) for name in
                    ("paired_memory_loss_weight", "paired_steady_loss_weight")]
    if any(not math.isfinite(value) or value < 0 for value in pair_weights):
        raise ValueError("paired loss weights must be finite and nonnegative")
    paired_hashes = {}
    for record in records:
        if record.quasisteady_force is None:
            continue
        quasi = np.asarray(record.quasisteady_force, dtype=np.float64)
        if (quasi.shape != record.force.shape or not np.isfinite(quasi).all()
                or not np.allclose(quasi[0], record.force[0], rtol=0, atol=1e-8)):
            raise DatasetGateError(f"{record.trajectory_id}: invalid paired quasisteady labels or initial force")
        if record.split != "train":
            raise DatasetGateError("Paired supervision is restricted to training groups")
        paired_hashes[record.trajectory_id] = hashlib.sha256(quasi.tobytes()).hexdigest()
    if any(pair_weights) and not paired_hashes:
        raise DatasetGateError("Positive paired loss weights require paired training labels")
    if pair_weights[1] and not getattr(model, "static_correction", False):
        raise ValueError("Paired steady supervision requires static_correction=True")
    device = torch.device(options["device"])
    if device.type == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("Local CUDA is required; CPU fallback is not automatic")
    # Disable TF32 as well as autocast: acceptance explicitly requests FP32.
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    seed = int(options["seed"])
    torch.manual_seed(seed)
    if device.type == "cuda":
        torch.cuda.manual_seed_all(seed)
    model.to(device=device, dtype=torch.float32)
    parameters = [parameter for parameter in model.parameters() if parameter.requires_grad]
    if not parameters:
        raise ValueError("No trainable memory parameters")
    optimizer = torch.optim.AdamW(parameters, lr=float(options["learning_rate"]),
                                 weight_decay=float(options["weight_decay"]))
    train = [t for t in records if t.split == "train"]
    valid = [t for t in records if t.split == "validation"]
    if not train or not valid:
        raise DatasetGateError("Training and validation trajectories required")
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    resume_path = output / "training_checkpoint.pt"
    best_path = output / "best_memory.pt"
    frozen_digest = hashlib.sha256()
    for key, value in sorted(model.state_dict().items()):
        if key.startswith("baseline.") or key in {
            "input_min", "input_range", "output_min", "output_range", "memory_center", "memory_scale"
        }:
            frozen_digest.update(key.encode())
            frozen_digest.update(value.detach().cpu().numpy().tobytes())
    if callable(getattr(model, "training_contract", None)):
        contract = model.training_contract()
    else:
        # Preserve the legacy fingerprint exactly for existing resume files.
        contract = {"hidden_size": model.hidden_size, "tau_min_s": model.tau_min_s,
                    "tau_max_s": model.tau_max_s,
                    "static_correction": getattr(model, "static_correction", False),
                    "frozen_baseline_sha256": frozen_digest.hexdigest()}
    if paired_hashes:
        contract["paired_quasisteady_sha256"] = paired_hashes
    identity = hashlib.sha256(json.dumps({"training": options, "data": dataset_fingerprint, "model": contract},
                                        sort_keys=True).encode()).hexdigest()
    start_epoch, best_epoch, stale = 1, 0, 0
    best_loss = math.inf
    best_state = None
    history: list[dict[str, Any]] = []
    elapsed_before = 0.0
    if resume_path.is_file():
        if not resume:
            raise FileExistsError("Training output already contains a checkpoint")
        checkpoint = torch.load(resume_path, map_location=device, weights_only=True)
        if checkpoint["identity"] != identity:
            raise ValueError("Resume configuration or dataset identity changed")
        model.load_state_dict(checkpoint["model_state_dict"])
        optimizer.load_state_dict(checkpoint["optimizer_state_dict"])
        best_state, best_loss = checkpoint["best_state_dict"], checkpoint["best_val_loss"]
        best_epoch, stale = checkpoint["best_epoch"], checkpoint["stale_checks"]
        start_epoch = checkpoint["epoch"] + 1
        history, elapsed_before = checkpoint["history"], checkpoint["elapsed_s"]
        torch.set_rng_state(checkpoint["torch_rng_state"].cpu())
        if device.type == "cuda" and checkpoint.get("cuda_rng_state") is not None:
            torch.cuda.set_rng_state_all([state.cpu() for state in checkpoint["cuda_rng_state"]])
    started = time.monotonic()
    if stale >= options["early_stopping_checks"]:
        start_epoch = options["max_epochs"] + 1
    for epoch in range(start_epoch, options["max_epochs"] + 1):
        epoch_start = time.monotonic()
        model.train()
        permutation = np.random.default_rng(seed + epoch).permutation(len(train))
        shuffled = [train[int(i)] for i in permutation]
        train_loss = 0.0
        for batch_index, trajectories in enumerate(_batches(shuffled, options["batch_size"])):
            x, y, dt, mask = _batch(trajectories, device)
            durations = dt.sum(dim=1)
            state = None
            optimizer.zero_grad(set_to_none=True)
            batch_loss = 0.0
            for start in range(0, x.shape[1], options["chunk_steps"]):
                stop = start + options["chunk_steps"]
                prediction, state = model.predict_sequence(x[:, start:stop], dt[:, start:stop], state,
                                                            mask=mask[:, start:stop])
                loss = trajectory_time_mse(prediction, y[:, start:stop], dt[:, start:stop],
                                           model.output_range, full_duration_s=durations)
                if any(pair_weights):
                    loss = loss + _paired_supervision_loss(
                        model, trajectories, x[:, start:stop], prediction,
                        y[:, start:stop], dt[:, start:stop], durations, start=start,
                        memory_weight=pair_weights[0], steady_weight=pair_weights[1],
                    )
                if start == 0 and options["initial_loss_weight"]:
                    loss = loss + float(options["initial_loss_weight"]) * (
                        (prediction[:, 0] - y[:, 0]) / model.output_range
                    ).square().mean(dim=-1).mean()
                if not torch.isfinite(loss):
                    raise FloatingPointError("Nonfinite training loss")
                loss.backward()
                state = state.detach()
                batch_loss += float(loss.detach())
            torch.nn.utils.clip_grad_norm_(parameters, float(options["gradient_clip"]), error_if_nonfinite=True)
            optimizer.step()
            train_loss += batch_loss * len(trajectories)
            if batch_index % 10 == 0:
                _write_json(output / "training_progress.json", {
                    "status": "training", "epoch": epoch, "batch": batch_index + 1,
                    "batches": math.ceil(len(train) / options["batch_size"]),
                    "elapsed_s": elapsed_before + time.monotonic() - started,
                    "best_epoch": best_epoch, "best_validation_loss": None if math.isinf(best_loss) else best_loss,
                    "test_evaluated": False,
                })
        validated = epoch % options["validation_interval"] == 0 or epoch == options["max_epochs"]
        valid_loss = _validation_loss(
            model, valid, device, options["batch_size"],
            float(options["initial_loss_weight"])
        ) if validated else None
        if valid_loss is not None:
            if not math.isfinite(valid_loss):
                raise FloatingPointError("Nonfinite validation loss")
            if valid_loss < best_loss:
                best_loss, best_epoch, stale = valid_loss, epoch, 0
                best_state = {key: value.detach().cpu().clone() for key, value in model.state_dict().items()}
            else:
                stale += 1
        history.append({"epoch": epoch, "training_loss": train_loss / len(train),
                        "validation_loss": valid_loss, "epoch_seconds": time.monotonic() - epoch_start})
        elapsed = elapsed_before + time.monotonic() - started
        checkpoint = {
            "identity": identity, "epoch": epoch, "model_state_dict": model.state_dict(),
            "optimizer_state_dict": optimizer.state_dict(), "best_state_dict": best_state,
            "best_val_loss": best_loss, "best_epoch": best_epoch, "stale_checks": stale,
            "history": history, "elapsed_s": elapsed, "torch_rng_state": torch.get_rng_state(),
            "cuda_rng_state": torch.cuda.get_rng_state_all() if device.type == "cuda" else None,
        }
        _save_torch(resume_path, checkpoint)
        _write_json(output / "training_history.json", history)
        _write_json(output / "training_progress.json", {
            "status": "training", "epoch": epoch, "max_epochs": options["max_epochs"],
            "training_loss": train_loss / len(train), "validation_loss": valid_loss,
            "best_epoch": best_epoch, "best_validation_loss": None if math.isinf(best_loss) else best_loss,
            "stale_validation_checks": stale, "elapsed_s": elapsed,
            "eta_max_epochs_s": float(np.mean([item["epoch_seconds"] for item in history[-10:]]))
                                  * (options["max_epochs"] - epoch),
            "test_evaluated": False,
        })
        if stale >= options["early_stopping_checks"]:
            break
    if best_state is None:
        raise RuntimeError("Training completed without a validated checkpoint")
    model.load_state_dict(best_state)
    model.eval()
    _save_torch(best_path, {"model_state_dict": best_state, "best_epoch": best_epoch,
                            "validation_loss": best_loss, "identity": identity})
    return {"best_epoch": best_epoch, "best_validation_loss": best_loss,
            "epochs_completed": history[-1]["epoch"], "elapsed_s": elapsed_before + time.monotonic() - started,
            "training_identity": identity, "device": str(device), "dtype": "float32"}


def train_from_config(
    config: dict[str, Any], data_root: str | Path, output_dir: str | Path,
    *, resume: bool = True, check_only: bool = False,
) -> dict[str, Any]:
    """Gate real sampling data, train one candidate, export it, and audit once."""
    from ALB.surrogate.thermal_memory import ThermalMemoryMLP, save_thermal_memory_package

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    sampling_summary_path = Path(data_root) / "sampling_summary.json"
    if not sampling_summary_path.is_file():
        raise DatasetGateError("A terminal sampling_summary.json is required before local training")
    sampling_summary = _json(sampling_summary_path)
    if sampling_summary.get("data_ready") is not True:
        raise DatasetGateError("Sampler physical/data readiness gate did not pass")
    records, gates = load_trajectories(data_root,
                                      expected_physical_source_hash=config.get("physical_source_hash"))
    # Time-scale and readiness changes are part of data identity: a resume must
    # not silently apply a newly changed physical-audit result to old weights.
    gates["dataset_fingerprint"] = hashlib.sha256(
        (gates["dataset_fingerprint"] + _sha256(sampling_summary_path)).encode()
    ).hexdigest()
    _write_json(output / "data_gate_report.json", gates)
    if check_only:
        return gates
    config_hash = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    completed = output / "completion.json"
    if completed.is_file():
        previous = _json(completed)
        if previous["config_sha256"] != config_hash or previous["dataset_fingerprint"] != gates["dataset_fingerprint"]:
            raise ValueError("Completed run does not match this config/data")
        return previous
    baseline_path = Path(config["baseline_package"])
    resolved_path = output / "resolved_training_config.json"
    if resolved_path.is_file() and _json(resolved_path) != config:
        raise ValueError("Existing training run has a different resolved configuration")
    _write_json(resolved_path, config)
    torch.manual_seed(int(config.get("training", {}).get("seed", TRAINING_DEFAULTS["seed"])))
    model_options = config.get("model", {})
    sampled_bounds = sampling_summary.get("thermal_memory_tau_bounds_s")
    explicit_bounds = (model_options.get("tau_min_s"), model_options.get("tau_max_s"))
    if all(value is not None for value in explicit_bounds):
        tau_bounds = explicit_bounds
        tau_source = "explicit_config"
    elif any(value is not None for value in explicit_bounds):
        raise ValueError("Both time-constant bounds must be provided together")
    elif isinstance(sampled_bounds, list) and len(sampled_bounds) == 2:
        tau_bounds = sampled_bounds
        tau_source = sampling_summary.get("time_scale_estimation", "sampling_summary")
    else:
        raise DatasetGateError("Sampling-derived thermal_memory_tau_bounds_s unavailable")
    model = ThermalMemoryMLP.from_baseline_package(
        baseline_path, hidden_size=int(model_options.get("hidden_size", 64)),
        tau_min_s=float(tau_bounds[0]), tau_max_s=float(tau_bounds[1]),
    )
    fit = fit_thermal_memory(model, records, output, training=config.get("training"),
                            dataset_fingerprint=gates["dataset_fingerprint"], resume=resume)
    device = torch.device(fit["device"])
    # Publish the selected model before expensive independent audits, so a
    # failure in an optional audit cannot destroy a trained candidate.
    package_metadata = {"training": fit, "data_gate": gates, "physical_config": config.get("physical_config"),
                        "thermal_memory_tau_bounds_s": list(tau_bounds), "time_constant_initialization_source": tau_source,
                        "baseline_manifest_sha256": _sha256(baseline_path / "manifest.json"),
                        "sampling_summary_sha256": _sha256(sampling_summary_path),
                        "initialization": "steady_first_input", "cold_start": False,
                        "variable_shaft_speed": False, "valid_time_domain": {
                            "dt_min_s": min(float(t.dt_s[1:].min()) for t in records if t.split == "train"),
                            "dt_max_s": max(float(t.dt_s[1:].max()) for t in records if t.split == "train"),
                            "history_max_s": max(float(t.time_s[-1] - t.time_s[0]) for t in records if t.split == "train"),
                        }}
    package_path = output / "model_package"
    if package_path.exists():
        from ALB.surrogate.thermal_memory import load_thermal_memory_package

        previous_package = _json(package_path / "metadata.json")
        if previous_package.get("training", {}).get("training_identity") != fit["training_identity"]:
            raise ValueError("Existing model package belongs to another training run")
        restored = load_thermal_memory_package(package_path, device=device)
        for key, value in model.state_dict().items():
            if not torch.equal(value, restored.state_dict()[key]):
                raise ValueError("Existing model package does not match the selected checkpoint")
    else:
        save_thermal_memory_package(model, package_path, metadata=package_metadata)
    report_path = output / "acceptance_report.json"
    if report_path.is_file():
        report = _json(report_path)
        if report.get("training_identity") != fit["training_identity"]:
            raise ValueError("Existing independent-test report belongs to another checkpoint")
    else:
        report = evaluate_acceptance(model, records, data_root=data_root, device=device,
                                     steady_validation_csv=config.get("steady_validation_csv"))
        report["training_identity"] = fit["training_identity"]
        report["candidate_scale_insufficient"] = gates["candidate_scale_insufficient"]
        report["sampling_acceptance_gaps"] = sampling_summary.get("acceptance_gaps", [])
        report["sampling_candidate_only"] = bool(sampling_summary.get("candidate_only", False))
        if report["status"] == "passed" and report["sampling_candidate_only"]:
            report["status"] = "incomplete"
        _write_json(report_path, report)
    report_markdown = output / "acceptance_report.md"
    report_markdown.write_text(_report_chinese(report), encoding="utf-8")
    _write_prediction_example(output)
    summary = {"status": "complete", "acceptance_status": report["status"],
               "accepted": report["status"] == "passed" and not gates["candidate_scale_insufficient"]
                           and not sampling_summary.get("candidate_only", False), **fit,
               "config_sha256": config_hash, "dataset_fingerprint": gates["dataset_fingerprint"],
               "candidate_scale_insufficient": gates["candidate_scale_insufficient"],
               "model_package": str(output / "model_package"), "report": str(report_path),
               "test_evaluated": True}
    _write_json(completed, summary)
    _write_json(output / "training_progress.json", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    """Run the local CUDA training stage or the read-only dataset gates."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--no-resume", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = train_from_config(_json(args.config), args.data_root, args.output_dir,
                                   resume=not args.no_resume, check_only=args.check_only)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False), flush=True)
        return 0
    except Exception as exc:
        _write_json(args.output_dir / "training_progress.json", {
            "status": "failed", "exception_type": type(exc).__name__, "error": str(exc),
        })
        raise


if __name__ == "__main__":
    raise SystemExit(main())
