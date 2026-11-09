"""Sample complete M35-family thermal histories under a bounded CPU budget.

The physical solver is advanced once per time sample in a private bearing.
Only complete trajectories receive a JSON commit marker. A restart replays an
unfinished trajectory from its steady initial temperature field; it never
pretends that a CSV row is a thermal checkpoint. No physics implementation is
changed here. Run this module with ``--config`` and ``--output-root``.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import queue
import time
import traceback
import uuid
import warnings
from collections.abc import Mapping
from typing import Any

import numpy as np


INPUT_COLUMNS = ("ex", "ey", "vx", "vy", "sx", "sy", "lambda_value",
                 "beta_nondim", "lr", "cq0", "cq1", "cq2")
SCHEMA = "alb.thermal-memory-trajectory.v1"
RUN_SCHEMA = "alb.thermal-memory-sampling.v1"
_HOURS = {"pilot": 3.0, "audit": 4.0, "production": 28.0, "finalize": 1.0}
_MAX_HOURS = {**_HOURS, "audit": 16.0}
_SOURCE_REQUIRED = ("miu", "c", "r", "l", "ps", "rho", "lx", "lz", "nx",
                    "nz", "bias", "thermal", "xrange", "zrange", "h_tank")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode("utf-8")).hexdigest()


def _file_hash(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def _replace_with_retry(source: Path, destination: Path) -> None:
    """Retry bounded Windows reader locks without weakening atomic commits.

    Readers without delete sharing may briefly block replacement. Permanent
    permission failures still propagate; unrelated I/O errors are never retried.
    """
    for attempt in range(8):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(min(.02 * 2 ** attempt, .25))


def _read_progress(path: Path) -> dict[str, Any] | None:
    """Ignore a temporarily unavailable telemetry file, not a committed label."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (PermissionError, FileNotFoundError):
        return None


def atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    """Publish a UTF-8 JSON record with a same-directory atomic replacement."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        _replace_with_retry(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_npz(path: Path, arrays: Mapping[str, np.ndarray]) -> None:
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with temporary.open("wb") as stream:
            np.savez_compressed(stream, **arrays)
            stream.flush()
            os.fsync(stream.fileno())
        _replace_with_retry(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def physical_constants(raw: Mapping[str, Any]) -> dict[str, float]:
    """Derive the original dimensional S8b/M35 input and force scales."""
    missing = set(_SOURCE_REQUIRED).difference(raw)
    if missing:
        raise ValueError(f"Merged physical_source is missing {sorted(missing)}")
    expected = {"miu": .0195, "c": .00012, "r": .04, "l": .06,
                "ps": 7e6, "rho": 872., "lx": 80., "lz": 2.,
                "nx": 59., "nz": 39., "bias": 45.}
    for key, value in expected.items():
        if not math.isclose(float(raw[key]), value, rel_tol=1e-12, abs_tol=1e-15):
            raise ValueError(f"physical_source.{key} differs from M35: {raw[key]}")
    thermal = raw["thermal"]
    for key, value in {"k_lub": .13, "t_in": 20., "beta": .03,
                       "cp_lub": 2000., "heat_partition": .9,
                       "max_delta_t": 80., "miu_min": 1e-4, "miu_max": 1.}.items():
        if not math.isclose(float(thermal[key]), value, rel_tol=1e-12):
            raise ValueError(f"physical_source.thermal.{key} differs from M35")
    mu, c, r, length, ps, rho = (float(raw[k]) for k in ("miu", "c", "r", "l", "ps", "rho"))
    lr = length / (2 * r)
    qw = ps * c**3 / (12 * mu * lr)
    return {
        "clearance": c, "force_scale": ps * length * r / 2,
        "lambda_per_hz": 1.5 * mu * 2 * math.pi * length**2 / (ps * c**2),
        "beta_nondim": float(thermal["beta"]) * float(thermal["heat_partition"]) * ps
                         / (rho * float(thermal["cp_lub"])),
        "lr": lr, "cq0": .6 * 1.22e-6 * math.sqrt(2 / rho) * math.sqrt(ps) / qw,
        "cq1": rho / (5 * (math.pi * c * .002)**2) * qw**2 / ps,
        "cq2": 128 * mu * .02 / (math.pi * .002**4) * qw / ps,
    }


def build_physical_config(raw: Mapping[str, Any], spin_frequency_hz: float, dt_s: float):
    """Map the preserved legacy source into the strict dimensional facade.

    Static valves expose prescribed spool inputs, while thermal dynamics remain
    enabled. Geometry, flow projection and material settings remain the M35
    family. The removed legacy thermal keys have no corresponding current field.
    """
    from ALB import BearingConfig
    from ALB.api._config_fields import DIMENSIONAL_FILM_FIELDS

    physical_constants(raw)
    if not 1 <= spin_frequency_hz <= 200 or not math.isfinite(dt_s) or dt_s <= 0:
        raise ValueError("frequency must be in [1,200] Hz and dt_s positive")
    film = {name: raw[field.native_name] for name, field in DIMENSIONAL_FILM_FIELDS.items()
            if field.native_name in raw and raw[field.native_name] is not None}
    film["rotation_frequency_hz"] = float(spin_frequency_hz)
    thermal = {key: value for key, value in raw["thermal"].items()
               if key not in {"flow_rate_factor", "pressure_backend", "dt"}}
    thermal.update(transient_enabled=True, iter_method="direct", tol=1e-6)
    return BearingConfig({
        "family": "active_lubricated", "unit_system": "dimensional",
        "time_step": float(dt_s), "node": 12, "film": film,
        "restrictors": {"positions": [[.5, .25], [.5, .5], [.5, .75]],
                        "supply_pressure": 7e6, "tank_pressure": 0.,
                        "orifice_diameter": .002, "orifice_length": .02,
                        "valve_area": 1.22e-6, "discharge_coefficient": .6,
                        "flow_projection": "nearest_node"},
        "tank": {"x_range": raw["xrange"], "z_range": raw["zrange"],
                 "depth_ratio": raw["h_tank"]},
        "valve": {"model": "static"}, "control": {"mode": "external_spool"},
        "thermal": thermal,
        "transforms": {"displacement_to_control": raw.get("gxy", [[1, 0], [0, 1]]),
                       "velocity_to_control": raw.get("gxyt", [[0, 0], [0, 0]])},
    })


@dataclasses.dataclass(frozen=True)
class TrajectorySpec:
    """One independent physical history and its immutable sampling identity."""

    trajectory_id: str
    group_id: str
    split: str
    kind: str
    spin_frequency_hz: float
    excitation_frequency_hz: float
    points_per_cycle: int
    cycles: int
    parameters: dict[str, Any]

    @property
    def dt_s(self) -> float:
        return 1 / (self.excitation_frequency_hz * self.points_per_cycle)


def _smoothstep(z: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    u = np.clip(z, 0., 1.)
    return u**3 * (10 - 15 * u + 6 * u**2), 30 * u**2 * (1 - u)**2


def trajectory_arrays(spec: TrajectorySpec, constants: Mapping[str, float]) -> dict[str, np.ndarray]:
    """Evaluate analytic motion and dimensionless velocities on a fixed grid.

    ``freq`` denotes shaft rotation; excitation frequency is separate. The
    velocity contract is ``v = de/dt / (2*pi*shaft_frequency)``. Last endpoints
    are retained; FFT consumers must exclude a repeated final endpoint.
    """
    n = spec.cycles * spec.points_per_cycle + 1
    t = np.arange(n, dtype=np.float64) * spec.dt_s
    p = spec.parameters
    w = 2 * np.pi * spec.excitation_frequency_hz
    duration = spec.cycles / spec.excitation_frequency_hz
    if spec.kind in {"periodic", "kc", "smoke"}:
        angle = w * t + float(p.get("phase", 0.))
        direction = int(p.get("direction", 1))
        amp = np.asarray(p["amplitudes"], dtype=float)
        center = np.asarray(p["center"], dtype=float)
        e = center + np.column_stack((amp[0] * np.cos(angle), direction * amp[1] * np.sin(angle)))
        de = np.column_stack((-w * amp[0] * np.sin(angle), direction * w * amp[1] * np.cos(angle)))
        if spec.kind == "periodic":
            # One-cycle quintic onset starts from a true stationary warm state.
            envelope, derivative = _smoothstep(t * spec.excitation_frequency_hz)
            de = envelope[:, None] * de + (derivative * spec.excitation_frequency_hz)[:, None] * (e - center)
            e = center + envelope[:, None] * (e - center)
        spool = np.asarray(p.get("spool_center", [0., 0.])) + np.sin(
            angle[:, None] + np.asarray(p.get("spool_phase", [0., 0.]))
        ) * np.asarray(p.get("spool_amplitudes", [0., 0.]))
        if spec.kind == "periodic":
            spool = np.asarray(p.get("spool_center", [0., 0.])) + envelope[:, None] * (spool - np.asarray(p.get("spool_center", [0., 0.])))
    elif spec.kind in {"smooth", "paired_history"}:
        start, end = p.get("transition_fraction", [.15, .65])
        q, dq = _smoothstep((t / duration - start) / (end - start))
        delta = np.asarray(p["end_center"]) - np.asarray(p["center"])
        e = np.asarray(p["center"]) + q[:, None] * delta
        de = dq[:, None] * delta / ((end - start) * duration)
        spool = np.asarray(p.get("spool_center", [0., 0.])) + q[:, None] * (
            np.asarray(p.get("end_spool", [0., 0.])) - np.asarray(p.get("spool_center", [0., 0.]))
        )
    else:
        raise ValueError(f"Unsupported trajectory kind {spec.kind}")
    velocity = de / (2 * np.pi * spec.spin_frequency_hz)
    if spec.kind == "kc":
        # Reproduce the original sampled PID with kp=kd=.3, ki=0 and static valves.
        sensor = np.array([[np.cos(np.pi / 4), np.sin(np.pi / 4)],
                           [np.cos(3 * np.pi / 4), np.sin(3 * np.pi / 4)]])
        error = np.clip(e @ sensor.T, -1., 1.)
        delta = np.vstack((np.zeros((1, 2)), np.diff(error, axis=0)))
        spool = np.clip(.3 * error + .3 / (2 * np.pi * 50.) * delta / spec.dt_s, -1., 1.)
    x = np.empty((n, 12), dtype=np.float64)
    x[:, :2], x[:, 2:4], x[:, 4:6] = e, velocity, spool
    x[:, 6] = constants["lambda_per_hz"] * spec.spin_frequency_hz
    for index, name in enumerate(INPUT_COLUMNS[7:], 7):
        x[:, index] = constants[name]
    validate_envelope(x)
    return {"time_s": t, "x": x}


def validate_envelope(x: np.ndarray) -> None:
    """Reject any sample outside the C4-equivalent M35 physical input domain."""
    if x.ndim != 2 or x.shape[1] != 12 or not np.isfinite(x).all():
        raise ValueError("Expected finite [N,12] M35 inputs")
    if (np.linalg.norm(x[:, :2], axis=1) >= .85).any():
        raise ValueError("e_norm must be < .85")
    if (np.linalg.norm(x[:, 2:4], axis=1) >= .4).any():
        raise ValueError("v_norm must be < .4")
    if (np.sum(x[:, :2] * x[:, 2:4], axis=1) >= .195).any():
        raise ValueError("signed e dot v must be < .195")
    if (np.abs(x[:, 4:6]) > .6 + 1e-12).any():
        raise ValueError("each spool component must be within [-.6,.6]")


def design_trajectories(seed: int, count: int, constants: Mapping[str, float], *,
                        prefix: str = "production", points_per_cycle: int = 64,
                        cycles: int = 4) -> list[TrajectorySpec]:
    """Generate deterministic grouped, bounded periodic and smooth histories.

    Two thirds are periodic and one third smooth. Frequency strata repeat every
    eight cases, so truncating a production budget preserves frequency coverage.
    A dense analytic-grid envelope check also protects between coarse samples.
    """
    rng = np.random.default_rng(seed)
    result = []
    for index in range(count):
        spin = float(1 + 199 * ((index % 8 + rng.random()) / 8))
        if index % 32 == 0:
            spin = 1.
        elif index % 32 == 7:
            spin = 200.
        kind = "smooth" if index % 3 == 2 else "periodic"
        # Rotate split positions between strata; a naive index % 8 split would
        # reserve only the highest shaft speeds for validation and testing.
        split_slot = (index // 8 + index % 8) % 8
        split = ("train" if split_slot < 6 else "validation" if split_slot == 6 else "test")
        if prefix != "production":
            split = "audit"
        for _ in range(10000):
            radius, angle = rng.uniform(.0, .85 - 1e-6), rng.uniform(-np.pi, np.pi)
            if index % 16 in (3, 4):
                radius = rng.uniform(.8, .85 - 1e-6)
            elif index % 16 in (6, 7):
                radius = rng.uniform(.02, .1)
            center = radius * np.array([np.cos(angle), np.sin(angle)])
            ratio = float((.25, .5, 1., 2.)[(index // 8 + index) % 4])
            if kind == "periodic":
                upper = min(.85 - 1e-6 - radius, (.4 - 1e-6) / ratio)
                amplitudes = rng.uniform(max(1e-8, upper * .02), max(2e-8, upper), size=2)
                if index % 16 in (6, 7):
                    amplitudes = np.full(2, upper * .999)
                spool_center = rng.uniform(-.5, .5, 2)
                spool_amplitudes = rng.uniform(0., .6 - np.abs(spool_center))
                params = {"center": center.tolist(), "amplitudes": amplitudes.tolist(),
                          "phase": float(rng.uniform(-np.pi, np.pi)),
                          "direction": int(rng.choice([-1, 1])),
                          "spool_center": spool_center.tolist(),
                          "spool_amplitudes": spool_amplitudes.tolist(),
                          "spool_phase": rng.uniform(-np.pi, np.pi, 2).tolist()}
                if index % 64 == 16:
                    ratio = .25
                    params.update(center=[0., 0.], amplitudes=[.85 - 1e-6, .001], phase=0.)
                elif index % 64 == 19:
                    boundary_amp = min(.85 - 1e-6, (.4 - 1e-6) / ratio)
                    params.update(center=[0., 0.], amplitudes=[boundary_amp, boundary_amp], phase=0.)
            else:
                end_angle, end_radius = rng.uniform(-np.pi, np.pi), rng.uniform(.0, .85 - 1e-6)
                params = {"center": center.tolist(),
                          "end_center": (end_radius * np.array([np.cos(end_angle), np.sin(end_angle)])).tolist(),
                          "spool_center": rng.uniform(-.6, .6, 2).tolist(),
                          "end_spool": rng.uniform(-.6, .6, 2).tolist()}
                if index % 64 == 2:
                    params.update(spool_center=[-.6, .6], end_spool=[.6, -.6])
            base = f"{prefix}_{index:04d}"
            spec = TrajectorySpec(base, base, split, kind, spin, spin * ratio,
                                  points_per_cycle, cycles, params)
            try:
                trajectory_arrays(dataclasses.replace(spec, points_per_cycle=1024), constants)
            except ValueError:
                continue
            result.append(spec)
            break
        else:
            raise RuntimeError("Could not design a valid M35 trajectory")
    return result


def design_coverage(specs: list[TrajectorySpec], constants: Mapping[str, float]) -> dict[str, Any]:
    """Report actual designed input coverage, independently of metadata bounds."""
    if not specs:
        return {"trajectories": 0}
    arrays = [trajectory_arrays(spec, constants)["x"] for spec in specs]
    x = np.concatenate(arrays)
    return {"trajectories": len(specs), "samples": len(x),
            "e_norm_max": float(np.linalg.norm(x[:, :2], axis=1).max()),
            "v_norm_max": float(np.linalg.norm(x[:, 2:4], axis=1).max()),
            "signed_edotv_min": float(np.sum(x[:, :2] * x[:, 2:4], axis=1).min()),
            "signed_edotv_max": float(np.sum(x[:, :2] * x[:, 2:4], axis=1).max()),
            "spool_min": x[:, 4:6].min(axis=0).tolist(), "spool_max": x[:, 4:6].max(axis=0).tolist(),
            "spin_frequency_hz": [min(s.spin_frequency_hz for s in specs), max(s.spin_frequency_hz for s in specs)],
            "excitation_ratios": sorted(set(s.excitation_frequency_hz / s.spin_frequency_hz for s in specs))}


def make_audits(seed: int, constants: Mapping[str, float], *, cases: int = 8,
                paired_cases: int = 12, kc_cycles: int = 4,
                cycles: int = 4) -> tuple[list[TrajectorySpec], dict[str, Any]]:
    """Design paired histories, time-refinement sets and historical KC orbits."""
    trajectories = []
    timestep = []
    for spec in design_trajectories(seed, cases, constants, prefix="resolution", cycles=cycles):
        ids = {}
        for ppc in (64, 128, 256):
            sid = f"{spec.group_id}_p{ppc}"
            trajectories.append(dataclasses.replace(spec, trajectory_id=sid, points_per_cycle=ppc))
            ids[ppc] = sid
        timestep.append({"case_id": spec.group_id, "coarse_id": ids[128],
                         "fine_id": ids[256], "low_id": ids[64]})
    pairs = []
    rng = np.random.default_rng(seed + 17)
    for index in range(paired_cases):
        spin = float(np.geomspace(1, 200, paired_cases)[index])
        common = rng.uniform(-.3, .3, 2).tolist()
        group = f"history_{index:03d}"
        ids = []
        for side in (0, 1):
            sid = f"{group}_{side}"
            # Both histories meet at half duration with zero derivatives, then hold.
            params = {"center": ([.55, .1] if side == 0 else [-.4, .3]),
                      "end_center": common, "spool_center": ([.55, -.45] if side == 0 else [-.55, .45]),
                      "end_spool": [0., 0.], "transition_fraction": [.1, .5]}
            spec = TrajectorySpec(sid, group, "audit", "paired_history", spin, .1 * spin, 128, cycles, params)
            trajectory_arrays(spec, constants)
            trajectories.append(spec)
            ids.append(sid)
        pairs.append({"case_id": group, "first_id": ids[0], "second_id": ids[1],
                      "shared_start_fraction": .5})
    kc = []
    for index, (cx, cy, amp) in enumerate(((10, -20, 10), (25, -25, 15), (35, -25, 20))):
        group = f"kc_{index:02d}"
        ids = []
        for direction in (1, -1):
            sid = group + ("_positive" if direction == 1 else "_negative")
            params = {"center": [cx / 120, cy / 120], "amplitudes": [amp / 120, amp / 120],
                      "direction": direction, "phase": 0.}
            spec = TrajectorySpec(sid, group, "audit", "kc", 50., 50., 128, kc_cycles, params)
            trajectory_arrays(spec, constants)
            trajectories.append(spec)
            trajectories.append(dataclasses.replace(spec, trajectory_id=sid + "_p256", points_per_cycle=256))
            ids.append(sid)
        kc.append({"case_id": group, "positive_id": ids[0], "negative_id": ids[1],
                   "positive_fine_id": ids[0] + "_p256", "negative_fine_id": ids[1] + "_p256",
                   "frequency_hz": 50., "discard_cycles": kc_cycles - 1,
                   "points_per_cycle": 128, "cycles": kc_cycles, "kp": .3, "ki": 0., "kd": .3,
                   "sensor_angles_deg": [45., 135.], "valve": "static"})
    return trajectories, {"timestep": {"cases": timestep}, "paired_history": {"cases": pairs},
                          "kc": {"cases": kc}}


def _diagnostics(bearing: Any, result: Any, force_scale: float) -> dict[str, np.ndarray]:
    """Read cached pad diagnostics without advancing solver or valve state."""
    pad_forces, temperatures, pressures, flows, iterations, transient = [], [], [], [], [], []
    for pad in bearing._runtime._pads:
        snapshot = pad.result_snapshot()
        pad_forces.append(np.asarray(snapshot.values["force"]) / force_scale)
        temperatures.append(float(snapshot.values["t_eff"]))
        iterations.append(int(snapshot.metadata["iterations"]))
        transient.append(bool(snapshot.metadata["transient"]))
        p_rows, q_rows = [], []
        model = pad.bearing.main_model
        for restrictor in pad.bearing.simple_models:
            if not hasattr(restrictor, "flow_info"):
                continue
            info = restrictor.flow_info(model)
            for item in info.get("flow_params", []):
                q_rows.append(float(item["q_vol"]))
                p_rows.append(float(model.nodes[int(item["node"])].p) * float(model.args["ps"]))
        if len(q_rows) != 3:
            raise RuntimeError("M35 diagnostics require exactly three flow holes per pad")
        pressures.append(p_rows)
        flows.append(q_rows)
    flow = np.asarray(flows)
    return {"pad_force_nondim": np.asarray(pad_forces), "pad_temperature_c": np.asarray(temperatures),
            "hole_pressure_pa": np.asarray(pressures), "hole_flow_m3_s": flow,
            "pad_net_flow_m3_s": flow.sum(axis=1),
            "pad_inlet_flow_m3_s": np.maximum(flow, 0.).sum(axis=1),
            "pad_thermal_iterations": np.asarray(iterations), "pad_transient": np.asarray(transient)}


def complete_record(root: Path, spec: TrajectorySpec, source_hash: str) -> dict[str, Any] | None:
    """Accept a committed artifact only when identity, digest and shape match."""
    path = root / "trajectories" / f"{spec.trajectory_id}.json"
    npz = path.with_suffix(".npz")
    if not path.exists() or not npz.exists():
        return None
    metadata = json.loads(path.read_text(encoding="utf-8"))
    if (metadata.get("trajectory_digest") != _digest(dataclasses.asdict(spec))
            or metadata.get("physical_source_sha256") != source_hash):
        raise ValueError(f"Cannot resume changed trajectory {spec.trajectory_id}")
    if not metadata.get("complete") or not metadata.get("converged"):
        return None
    if metadata.get("schema") != SCHEMA or metadata.get("input_cols") != list(INPUT_COLUMNS):
        raise ValueError(f"Completed trajectory contract mismatch: {npz}")
    if metadata["file_sha256"] != _file_hash(npz):
        raise ValueError(f"Completed trajectory digest mismatch: {npz}")
    with np.load(npz, allow_pickle=False) as arrays:
        n = spec.cycles * spec.points_per_cycle + 1
        if arrays["time_s"].shape != (n,) or arrays["x"].shape != (n, 12) or arrays["force_nondim"].shape != (n, 2):
            raise ValueError(f"Completed trajectory shape mismatch: {npz}")
        if arrays["sample_converged"].shape != (n,) or not arrays["sample_converged"].all():
            raise ValueError(f"Completed trajectory contains an unconverged sample: {npz}")
        if not np.isfinite(arrays["force_nondim"]).all():
            raise ValueError(f"Completed trajectory contains nonfinite force: {npz}")
        np.testing.assert_allclose(arrays["time_s"], np.arange(n) * spec.dt_s, atol=1e-12, rtol=1e-12)
        validate_envelope(arrays["x"])
    return metadata


def sample_trajectory(spec: TrajectorySpec, raw: Mapping[str, Any], root: Path | str,
                      source_hash: str, deadline: float) -> dict[str, Any]:
    """Compute and atomically commit one complete sequential thermal trajectory.

    The deadline is a Unix timestamp shared with the controller. A late or
    failed trajectory is not committed; no later step reuses partially advanced
    pad states. The parent additionally terminates workers at the phase deadline.
    """
    from ALB import build_bearing

    root = Path(root)
    existing = complete_record(root, spec, source_hash)
    if existing:
        return existing
    constants = physical_constants(raw)
    arrays = trajectory_arrays(spec, constants)
    started = time.perf_counter()
    bearing = build_bearing(build_physical_config(raw, spec.spin_frequency_hz, spec.dt_s))
    build_seconds = time.perf_counter() - started
    force, converged_samples, step_seconds, diagnostics = [], [], [], {}
    last_progress = 0.
    for step, (current_time, x) in enumerate(zip(arrays["time_s"], arrays["x"])):
        if time.time() >= deadline:
            raise TimeoutError("Shared sampling deadline reached before the next physical step")
        step_started = time.perf_counter()
        result = bearing.calculate(displacement=constants["clearance"] * x[:2],
                                   velocity=constants["clearance"] * 2 * np.pi * spec.spin_frequency_hz * x[2:4],
                                   time=float(current_time), spool=x[4:6])
        step_seconds.append(time.perf_counter() - step_started)
        if not result.convergence.converged or not np.isfinite(result.force).all():
            raise RuntimeError("A physical sample did not converge; trajectory must restart")
        force.append(np.asarray(result.force) / constants["force_scale"])
        converged_samples.append(bool(result.convergence.converged))
        for key, value in _diagnostics(bearing, result, constants["force_scale"]).items():
            if not np.isfinite(value).all():
                raise RuntimeError(f"Nonfinite physical diagnostic {key}; trajectory rejected")
            diagnostics.setdefault(key, []).append(value)
        if time.time() - last_progress >= 15 or step + 1 == len(arrays["time_s"]):
            try:
                atomic_json(root / "progress" / f"{spec.trajectory_id}.json",
                        {"trajectory_id": spec.trajectory_id, "complete": False,
                         "completed_steps": step + 1, "total_steps": len(arrays["time_s"]),
                         "elapsed_s": time.perf_counter() - started,
                         "build_seconds": build_seconds,
                         "steady_initialization_seconds": step_seconds[0],
                         "transient_seconds": sum(step_seconds[1:]), "transient_steps": step,
                         "p75_step_seconds": float(np.quantile(step_seconds[1:], .75)) if step else None,
                         "updated_at_unix": time.time()})
            except PermissionError as exc:
                # Telemetry must not discard an otherwise valid thermal history.
                # Final NPZ/JSON publication below remains a strict commit gate.
                warnings.warn(f"Progress publication deferred for {spec.trajectory_id}: {exc}",
                              RuntimeWarning, stacklevel=2)
            last_progress = time.time()
    arrays["force_nondim"] = np.asarray(force)
    arrays["sample_converged"] = np.asarray(converged_samples, dtype=bool)
    arrays["calculate_seconds"] = np.asarray(step_seconds)
    arrays.update({key: np.asarray(value) for key, value in diagnostics.items()})
    if arrays["pad_transient"][0].any() or not arrays["pad_transient"][1:].all():
        raise RuntimeError("Steady initialization / transient continuation contract failed")
    elapsed = time.perf_counter() - started
    npz = root / "trajectories" / f"{spec.trajectory_id}.npz"
    _atomic_npz(npz, arrays)
    metadata = {"schema": SCHEMA, **dataclasses.asdict(spec), "base_id": spec.group_id,
                "physical_dt_s": spec.dt_s, "physical_source_sha256": source_hash,
                "trajectory_digest": _digest(dataclasses.asdict(spec)), "input_cols": list(INPUT_COLUMNS),
                "initialization": "steady_first_input", "force_scale": constants["force_scale"],
                "build_seconds": build_seconds, "steady_initialization_seconds": step_seconds[0],
                "transient_seconds": sum(step_seconds[1:]), "transient_steps": len(step_seconds) - 1,
                "p75_step_seconds": float(np.quantile(step_seconds[1:], .75)) if len(step_seconds) > 1 else None,
                "n_samples": len(force), "elapsed_s": elapsed, "complete": True, "converged": True,
                "file_sha256": _file_hash(npz), "completed_at_unix": time.time()}
    atomic_json(npz.with_suffix(".json"), metadata)
    return metadata


def _worker(spec: TrajectorySpec, raw: dict[str, Any], root: str, source_hash: str,
            deadline: float, messages: Any) -> None:
    """Spawn target; failures are isolated and retain bounded diagnostic evidence."""
    started = time.perf_counter()
    try:
        record = sample_trajectory(spec, raw, root, source_hash, deadline)
        messages.put({"id": spec.trajectory_id, "ok": True, "elapsed_s": record["elapsed_s"],
                      "n_samples": record["n_samples"]})
    except BaseException as exc:
        failure = {"trajectory_id": spec.trajectory_id, "complete": False,
                   "elapsed_s": time.perf_counter() - started,
                   "error_type": type(exc).__name__, "error": str(exc)[:2000],
                   "traceback": traceback.format_exc(limit=12), "failed_at_unix": time.time()}
        atomic_json(Path(root) / "failures" / f"{spec.trajectory_id}.json", failure)
        messages.put({"id": spec.trajectory_id, "ok": False, "error": failure["error"],
                      "elapsed_s": failure["elapsed_s"]})


def _phase_timings(records: list[dict[str, Any]], failures: list[dict[str, Any]], root: Path) -> dict[str, Any]:
    """Separate measured construction, steady start, propagation and failed-work cost.

    Step quantiles pool actual transient calls, excluding the steady first call.
    Older committed records without timing fields remain resumable but are
    explicitly excluded from the component estimate.
    """
    timed = [r for r in records if "build_seconds" in r]
    steps = []
    for record in timed:
        with np.load(root / "trajectories" / (record["trajectory_id"] + ".npz"), allow_pickle=False) as arrays:
            steps.extend(arrays["calculate_seconds"][1:].tolist())
    quantile = lambda values: float(np.quantile(values, .75)) if values else None
    return {"timed_trajectories": len(timed), "unmeasured_trajectories": len(records) - len(timed),
            "build_seconds": sum(r["build_seconds"] for r in timed),
            "steady_initialization_seconds": sum(r["steady_initialization_seconds"] for r in timed),
            "transient_seconds": sum(r["transient_seconds"] for r in timed),
            "transient_steps": len(steps), "p75_step_seconds": quantile(steps),
            "p75_build_seconds": quantile([r["build_seconds"] for r in timed]),
            "p75_steady_initialization_seconds": quantile([r["steady_initialization_seconds"] for r in timed]),
            "failure_count": len(failures), "failure_elapsed_s": sum(r["elapsed_s"] for r in failures),
            "p75_failure_elapsed_s": quantile([r["elapsed_s"] for r in failures])}


def configure_resources(workers: int, cache_root: Path) -> None:
    """Limit child math libraries and the controller's inherited CPU affinity."""
    if not 1 <= workers <= 32:
        raise ValueError("workers must be between 1 and 32")
    for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "NUMBA_NUM_THREADS"):
        os.environ[name] = "1"
    cache_root.mkdir(parents=True, exist_ok=True)
    os.environ["NUMBA_CACHE_DIR"] = str(cache_root.resolve())
    if hasattr(os, "sched_getaffinity"):
        available = sorted(os.sched_getaffinity(0))
        os.sched_setaffinity(0, set(available[:min(32, len(available))]))
    elif os.name == "nt":
        import ctypes
        kernel = ctypes.windll.kernel32
        # Explicit pointer signatures are required on 64-bit Windows; ctypes'
        # default c_int return truncates the pseudo process HANDLE.
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        kernel.GetProcessAffinityMask.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                                  ctypes.POINTER(ctypes.c_size_t))
        kernel.GetProcessAffinityMask.restype = ctypes.c_int
        kernel.SetProcessAffinityMask.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
        kernel.SetProcessAffinityMask.restype = ctypes.c_int
        process = kernel.GetCurrentProcess()
        process_mask, system_mask = ctypes.c_size_t(), ctypes.c_size_t()
        if not kernel.GetProcessAffinityMask(process, ctypes.byref(process_mask), ctypes.byref(system_mask)):
            raise OSError("Cannot inspect Windows processor affinity")
        cpus = [i for i in range(64) if process_mask.value & (1 << i)][:32]
        if not cpus or not kernel.SetProcessAffinityMask(process, ctypes.c_size_t(sum(1 << i for i in cpus))):
            raise OSError("Cannot constrain sampling to at most 32 logical processors")


def run_phase(specs: list[TrajectorySpec], raw: dict[str, Any], root: Path, source_hash: str,
              workers: int, deadline: float, phase: str, absolute_deadline: float) -> dict[str, Any]:
    """Run at most 32 independent histories and terminate only owned children.

    Unlike executor shutdown, this controller never waits indefinitely for an
    in-flight nonlinear solve after a phase deadline. Complete commit markers
    are authoritative even if a worker's queue message was lost on exit.
    """
    context = mp.get_context("spawn")
    messages = context.Queue()
    pending, completed, failed, durations = [], [], [], []
    for spec in specs:
        old = complete_record(root, spec, source_hash)
        if old:
            completed.append(spec.trajectory_id)
            durations.append(float(old["elapsed_s"]))
        else:
            pending.append(spec)
    active: dict[str, tuple[Any, TrajectorySpec]] = {}
    worker_started: dict[str, float] = {}
    resumed_ids = set(completed)
    cursor, started, last_publish = 0, time.time(), 0.
    try:
        while cursor < len(pending) or active:
            now = time.time()
            if now >= min(deadline, absolute_deadline):
                break
            while cursor < len(pending) and len(active) < workers:
                spec = pending[cursor]
                cursor += 1
                process = context.Process(target=_worker, args=(spec, raw, str(root), source_hash,
                                                                 min(deadline, absolute_deadline), messages))
                process.start()
                active[spec.trajectory_id] = (process, spec)
                worker_started[spec.trajectory_id] = time.perf_counter()
            try:
                message = messages.get(timeout=min(1., max(.001, deadline - now)))
                sid = message["id"]
                if message["ok"]:
                    if sid not in completed:
                        completed.append(sid)
                        durations.append(float(message["elapsed_s"]))
                elif sid not in failed:
                    failed.append(sid)
            except queue.Empty:
                pass
            for sid, (process, spec) in list(active.items()):
                if not process.is_alive():
                    process.join(timeout=.1)
                    record = complete_record(root, spec, source_hash)
                    if record and sid not in completed:
                        completed.append(sid)
                        durations.append(float(record["elapsed_s"]))
                    elif not record and sid not in failed:
                        failed.append(sid)
                        failure_path = root / "failures" / (sid + ".json")
                        if not failure_path.exists():
                            atomic_json(failure_path, {"trajectory_id": sid, "complete": False,
                                        "elapsed_s": time.perf_counter() - worker_started[sid],
                                        "error_type": "WorkerExited", "error": f"Worker exit code {process.exitcode}",
                                        "failed_at_unix": time.time()})
                    del active[sid]
            if time.time() - last_publish >= 10:
                remaining = len(specs) - len(completed) - len(failed)
                p75 = float(np.quantile(durations, .75)) if durations else None
                eta = remaining * p75 * 1.25 / workers if p75 is not None else None
                live = []
                for sid in active:
                    progress_path = root / "progress" / (sid + ".json")
                    progress = _read_progress(progress_path)
                    if progress is not None and progress["updated_at_unix"] >= started:
                        live.append(progress)
                if p75 is None and live:
                    estimates = [p["build_seconds"] + p["steady_initialization_seconds"]
                                 + (p["total_steps"] - 1) * p["p75_step_seconds"]
                                 for p in live if p.get("p75_step_seconds") is not None]
                    if not estimates:
                        estimates = [p["elapsed_s"] / p["completed_steps"] * p["total_steps"] for p in live]
                    p75 = float(np.quantile(estimates, .75))
                    eta = remaining * p75 * 1.25 / workers
                status = {"schema": RUN_SCHEMA, "state": "running", "phase": phase,
                          "completed": len(completed), "failed": len(failed), "total": len(specs),
                          "active_workers": len(active), "worker_limit": workers,
                          "phase_deadline_unix": deadline, "absolute_deadline_unix": absolute_deadline,
                          "updated_at_unix": time.time(), "eta_seconds_conservative": eta,
                          "p75_trajectory_seconds": p75, "active_trajectory_progress": live,
                          "completed_steps_in_active_trajectories": sum(p["completed_steps"] for p in live)}
                atomic_json(root / "status.json", status)
                print(json.dumps(status), flush=True)
                last_publish = time.time()
    finally:
        for process, _ in active.values():
            if process.is_alive():
                process.terminate()
        for process, _ in active.values():
            process.join(timeout=3)
            if process.is_alive():
                process.kill()
                process.join(timeout=1)
        messages.close()
    # Recover any complete atomic outputs produced just before termination.
    records = [record for spec in specs if (record := complete_record(root, spec, source_hash))]
    complete_ids = {r["trajectory_id"] for r in records}
    failure_records = []
    for sid, launched in worker_started.items():
        if sid in complete_ids:
            continue
        failure_path = root / "failures" / (sid + ".json")
        failure = json.loads(failure_path.read_text(encoding="utf-8")) if failure_path.exists() else None
        if failure is None or failure.get("failed_at_unix", 0.) < started:
            failure = {"trajectory_id": sid, "complete": False, "elapsed_s": time.perf_counter() - launched,
                       "error_type": "WorkerInterrupted", "error": "Worker exited or was stopped without a committed trajectory",
                       "failed_at_unix": time.time()}
            atomic_json(failure_path, failure)
        failure_records.append(failure)
    elapsed_s = time.time() - started
    samples = sum(r["n_samples"] for r in records)
    fresh_samples = sum(r["n_samples"] for r in records if r["trajectory_id"] not in resumed_ids)
    p75_full = float(np.quantile([r["elapsed_s"] for r in records], .75)) if records else None
    remaining_seconds = max(0., absolute_deadline - time.time())
    return {"phase": phase, "requested": len(specs), "completed": len(records),
            "failed": len(failure_records), "failed_ids": [r["trajectory_id"] for r in failure_records], "elapsed_s": elapsed_s,
            "budget_exhausted": time.time() >= min(deadline, absolute_deadline),
            "trajectory_seconds": [r["elapsed_s"] for r in records],
            "sample_count": samples, "timings": _phase_timings(records, failure_records, root),
            "p75_full_trajectory_s": p75_full,
            "measured_wall_steps_per_second": fresh_samples / max(elapsed_s, 1e-12),
            "resumed_trajectories": len(resumed_ids), "newly_completed_samples": fresh_samples,
            "nominal_384_production_eta_s": p75_full * 384 / workers * 1.25 if p75_full else None,
            "remaining_budget_capacity_rounded32": int(remaining_seconds * workers / (1.25 * p75_full)) // 32 * 32 if p75_full else 0,
            "nominal_eta_assumption": "Same cost as measured pilot histories; 64 points per cycle and 4 cycles; recomputed after refinement and horizon selection"}


def force_nrmse(reference: np.ndarray, candidate: np.ndarray) -> float:
    """Normalize force error by trajectory energy, with an absolute zero floor."""
    return float(np.linalg.norm(candidate - reference) / max(np.linalg.norm(reference), 1e-12))


def audit_results(root: Path, manifests: dict[str, Any], tolerance: float) -> dict[str, Any]:
    """Evaluate common-time refinement and matched-input history evidence."""
    refinement, history, kc = [], [], []
    def read(sid: str) -> dict[str, np.ndarray] | None:
        path = root / "trajectories" / f"{sid}.npz"
        if not path.with_suffix(".json").exists():
            return None
        with np.load(path, allow_pickle=False) as source:
            return {key: source[key] for key in source.files}
    for case in manifests["timestep"]["cases"]:
        coarse, fine = read(case["coarse_id"]), read(case["fine_id"])
        row = {"case_id": case["case_id"], "complete": coarse is not None and fine is not None, "passed": False}
        if row["complete"]:
            assert coarse is not None and fine is not None
            if not np.allclose(coarse["time_s"], fine["time_s"][::2], atol=1e-12, rtol=1e-12):
                raise ValueError("Refinement trajectories do not align in physical time")
            error = force_nrmse(fine["force_nondim"][::2], coarse["force_nondim"])
            row.update(force_nrmse_coarse_fine=error, passed=error <= tolerance)
            low = read(case["low_id"])
            if low is not None and coarse["time_s"].shape[0] == 2 * low["time_s"].shape[0] - 1:
                row["force_nrmse_low_coarse"] = force_nrmse(coarse["force_nondim"][::2], low["force_nondim"])
            for key in ("pad_force_nondim", "pad_temperature_c", "hole_pressure_pa", "hole_flow_m3_s",
                        "pad_net_flow_m3_s", "pad_inlet_flow_m3_s"):
                row[key + "_relative_l2"] = force_nrmse(fine[key][::2], coarse[key])
        refinement.append(row)
    for case in manifests["paired_history"]["cases"]:
        a, b = read(case["first_id"]), read(case["second_id"])
        row = {"case_id": case["case_id"], "complete": a is not None and b is not None, "observable": False}
        if row["complete"]:
            assert a is not None and b is not None
            start = int((len(a["x"]) - 1) * case["shared_start_fraction"])
            np.testing.assert_allclose(a["x"][start:], b["x"][start:], atol=1e-12, rtol=1e-12)
            gap = float(np.max(np.linalg.norm(a["force_nondim"][start:] - b["force_nondim"][start:], axis=1)))
            row.update(max_force_history_gap=gap, observable=gap > 2e-5)
        history.append(row)
    for case in manifests["kc"]["cases"]:
        row = {"case_id": case["case_id"], "complete": True, "periodic_force_converged": True,
               "time_resolution_passed": True}
        for direction in ("positive", "negative"):
            data = read(case[direction + "_id"])
            if data is None:
                row["complete"] = row["periodic_force_converged"] = False
                continue
            points = case["points_per_cycle"]
            force = data["force_nondim"][:-1]
            error = force_nrmse(force[-points:], force[-2 * points:-points])
            row[direction + "_last_cycle_nrmse"] = error
            row["periodic_force_converged"] &= error <= tolerance
            fine = read(case[direction + "_fine_id"])
            if fine is None:
                row["complete"] = row["time_resolution_passed"] = False
            else:
                refinement_error = force_nrmse(fine["force_nondim"][::2], data["force_nondim"])
                row[direction + "_time_resolution_nrmse"] = refinement_error
                row["time_resolution_passed"] &= refinement_error <= tolerance
        kc.append(row)
    passed = bool(refinement) and all(row["passed"] for row in refinement)
    low_passed = passed and all(row.get("force_nrmse_low_coarse", math.inf) <= tolerance for row in refinement)
    return {"resolution": refinement, "paired_history": history, "kc": kc,
            "resolution_passed": passed, "history_observable": any(row["observable"] for row in history),
            "low_resolution_passed": low_passed,
            "kc_complete": all(row["complete"] and row["periodic_force_converged"]
                               and row["time_resolution_passed"] for row in kc)}


def estimate_time_scales(root: Path, manifests: Mapping[str, Any]) -> dict[str, Any]:
    """Estimate decay time from matched-input history pairs and report support.

    A log-linear decay fit is an initialization guide, not a proof of a single
    thermal pole. Fits require observable decay and R2 >= .6. If none qualify,
    the resolved time interval supplies explicit exploratory bounds instead.
    """
    estimates, dts, durations = [], [], []
    for case in manifests["paired_history"]["cases"]:
        paths = [root / "trajectories" / (case[key] + ".npz") for key in ("first_id", "second_id")]
        if not all(path.with_suffix(".json").exists() for path in paths):
            continue
        with np.load(paths[0], allow_pickle=False) as a, np.load(paths[1], allow_pickle=False) as b:
            t = a["time_s"]
            dts.append(float(t[1] - t[0]))
            durations.append(float(t[-1] - t[0]))
            start = int((len(t) - 1) * case["shared_start_fraction"])
            for key in ("pad_temperature_c", "force_nondim"):
                gap = np.linalg.norm(a[key][start:] - b[key][start:], axis=1)
                floor = 1e-7 if key == "pad_temperature_c" else 1e-8
                mask = gap > max(floor, float(gap.max()) * .01)
                if mask.sum() < 6 or gap[0] <= floor or gap[-1] > .8 * gap[0]:
                    continue
                clock = t[start:][mask] - t[start]
                observed = np.log(gap[mask])
                slope, intercept = np.polyfit(clock, observed, 1)
                residual = float(np.sum((observed - (slope * clock + intercept))**2))
                total = float(np.sum((observed - observed.mean())**2))
                r2 = 1 - residual / max(total, 1e-30)
                if slope < 0 and r2 >= .6:
                    estimates.append({"case_id": case["case_id"], "observable": key,
                                      "tau_s": float(-1 / slope), "fit_r2": r2})
                    break
    if not dts:
        return {"thermal_memory_tau_bounds_s": None, "effective_time_scale_s": None,
                "dt_range_s": None, "duration_range_s": None,
                "time_scale_estimation": {"method": "unavailable", "fits": []}}
    if estimates:
        values = [entry["tau_s"] for entry in estimates]
        lower = max(min(dts) / 10, min(values) / 10)
        upper = max(lower * 10, max(values) * 10)
        effective = float(np.quantile(values, .9))
        method = "matched_input_history_decay"
    else:
        lower, upper = min(dts) / 10, max(durations)
        effective = None
        method = "resolved_time_range_fallback"
    return {"thermal_memory_tau_bounds_s": [lower, upper],
            "effective_time_scale_s": effective, "dt_range_s": [min(dts), max(dts)],
            "duration_range_s": [min(durations), max(durations)],
            "time_scale_estimation": {"method": method, "fits": estimates}}


def adapt_history_horizons(specs: list[TrajectorySpec], time_scale_s: float | None) -> list[TrajectorySpec]:
    """Lengthen nominal histories toward five measured decay times, up to 16 cycles.

    The cap controls per-trajectory work and is recorded as an acceptance gap if
    reached before the measured target. Such trajectories are still valid
    transient supervision; the cap must not be described as steady convergence.
    """
    if time_scale_s is None:
        return specs
    result = []
    for spec in specs:
        requested = math.ceil(5 * time_scale_s * spec.excitation_frequency_hz) + (spec.kind == "periodic")
        cycles = max(spec.cycles, min(16, requested))
        parameters = {**spec.parameters, "history_target_s": 5 * time_scale_s,
                      "history_target_met": cycles / spec.excitation_frequency_hz >= 5 * time_scale_s}
        result.append(dataclasses.replace(spec, cycles=cycles, parameters=parameters))
    return result


def load_config(path: Path) -> dict[str, Any]:
    """Load a bounded run config and resolve its preserved physical source."""
    config = json.loads(path.read_text(encoding="utf-8"))
    allowed = {"run_id", "seed", "workers", "physical_source", "source_sha256", "budgets_hours",
               "total_hours", "production", "pilot", "audit", "force_resolution_tolerance"}
    unknown = set(config).difference(allowed)
    if unknown:
        raise ValueError(f"Unknown sampling configuration keys: {sorted(unknown)}")
    if not isinstance(config.get("run_id"), str) or not config["run_id"] or any(
            ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in config["run_id"]):
        raise ValueError("run_id must be a nonempty ASCII filename identifier")
    config.setdefault("seed", 20260923)
    config.setdefault("workers", 32)
    if isinstance(config["workers"], bool) or not isinstance(config["workers"], int) or not 1 <= config["workers"] <= 32:
        raise ValueError("workers must be an integer in [1,32]")
    config.setdefault("total_hours", 36.)
    config["budgets_hours"] = {**_HOURS, **config.get("budgets_hours", {})}
    if set(config["budgets_hours"]) != set(_HOURS):
        raise ValueError("Unknown budget phase")
    if not 0 < float(config["total_hours"]) <= 36:
        raise ValueError("total_hours must be positive and at most 36")
    if any(not math.isfinite(float(v)) or float(v) <= 0 for v in config["budgets_hours"].values()):
        raise ValueError("All phase budgets must be positive finite hours")
    if any(float(config["budgets_hours"][name]) > _MAX_HOURS[name] for name in _HOURS):
        raise ValueError("A phase budget exceeds its approved 3/16/28/1 hour ceiling")
    if sum(config["budgets_hours"].values()) > config["total_hours"] + 1e-10:
        raise ValueError("Phase budgets exceed the absolute total budget")
    defaults = {"production": {"max_trajectories": 384, "min_trajectories": 192,
                                "points_per_cycle": 64, "cycles": 4},
                "pilot": {"trajectories": 32},
                "audit": {"timestep_cases": 8, "paired_history_cases": 12, "kc_cycles": 4}}
    for key, values in defaults.items():
        if set(config.get(key, {})).difference(values):
            raise ValueError(f"Unknown {key} setting")
        config[key] = {**values, **config.get(key, {})}
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 1 for v in config[key].values()):
            raise ValueError(f"{key} settings must be positive integers")
    if config["production"]["points_per_cycle"] != 64:
        raise ValueError("Nominal production starts at 64 points per cycle; audits may refine it")
    if config["production"]["max_trajectories"] < config["production"]["min_trajectories"]:
        raise ValueError("max_trajectories is smaller than min_trajectories")
    if config["audit"]["kc_cycles"] < 3:
        raise ValueError("KC audit requires at least three cycles")
    config.setdefault("force_resolution_tolerance", .005)
    if not 0 < config["force_resolution_tolerance"] <= .005:
        raise ValueError("force_resolution_tolerance must be in (0,.005]")
    source = config.get("physical_source")
    if isinstance(source, str):
        source_path = (path.parent / source).resolve()
        source_hash = _file_hash(source_path)
        raw = json.loads(source_path.read_text(encoding="utf-8"))
    elif isinstance(source, dict):
        raw, source_hash = source, _digest(source)
    else:
        raise ValueError("physical_source must be a merged JSON path or object")
    if config.get("source_sha256") and config["source_sha256"] != source_hash:
        raise ValueError("physical_source SHA-256 does not match configured provenance")
    physical_constants(raw)
    config["physical_source"] = raw
    config["source_sha256"] = source_hash
    return config


def _completed_pilot_report(root: Path, specs: list[TrajectorySpec], source_hash: str) -> dict[str, Any]:
    """Reuse a finished pilot only when its report matches committed artifacts.

    Later-phase recovery must preserve measured wall time and failed-work cost.
    Re-running the pilot would otherwise retry old failures or replace those
    measurements with near-zero resume times. Each complete artifact is still
    checked against the original trajectory and physical-source identities.
    """
    report = json.loads((root / "pilot_summary.json").read_text(encoding="utf-8"))
    expected = {spec.trajectory_id for spec in specs}
    failed = report.get("failed_ids", [])
    if (report.get("phase") != "pilot" or report.get("requested") != len(specs)
            or not isinstance(failed, list) or any(not isinstance(item, str) for item in failed)
            or len(set(failed)) != len(failed) or not set(failed).issubset(expected)
            or report.get("failed") != len(failed)
            or report.get("completed") != len(specs) - len(failed)
            or report.get("completed", 0) < 1):
        raise ValueError("Saved pilot report does not match the original pilot design")
    committed = {spec.trajectory_id for spec in specs if complete_record(root, spec, source_hash)}
    if committed != expected.difference(failed):
        raise ValueError("Saved pilot report does not match committed trajectory artifacts")
    return report


def run_pipeline(config: dict[str, Any], root: Path, *, smoke: bool = False) -> dict[str, Any]:
    """Execute pilot, reserved audits and bounded production with durable ETA."""
    root.mkdir(parents=True, exist_ok=True)
    configure_resources(config["workers"], root / "cache" / "numba")
    raw, source_hash = config["physical_source"], config["source_sha256"]
    constants = physical_constants(raw)
    config_hash = _digest(config)
    manifest_path = root / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest["config_sha256"] != config_hash or manifest.get("smoke", False) != smoke:
            raise ValueError("Run identity/config changed; select a new output root")
    else:
        started = time.time()
        absolute = started + (min(300, 3600 * config["total_hours"]) if smoke else 3600 * config["total_hours"])
        manifest = {"schema": RUN_SCHEMA, "run_id": config["run_id"], "config_sha256": config_hash,
                    "physical_source_sha256": source_hash, "started_at_unix": started,
                    "absolute_deadline_unix": absolute, "smoke": smoke, "worker_limit": config["workers"],
                    "input_cols": list(INPUT_COLUMNS), "constants": constants, "phases": {}}
        atomic_json(manifest_path, manifest)
    absolute = manifest["absolute_deadline_unix"]
    if smoke:
        spec = TrajectorySpec("smoke_0000", "smoke_0000", "audit", "smoke", 50., 25., 2, 1,
                              {"center": [.2, .2], "amplitudes": [.002, .002]})
        report = run_phase([spec], raw, root, source_hash, 1, absolute, "smoke", absolute)
        summary = {"schema": RUN_SCHEMA, "state": "completed" if report["completed"] == 1 else "failed",
                   "data_ready": False, "readiness_failures": ["smoke_only"], "phase_counts": {"smoke": report}}
        atomic_json(root / "sampling_summary.json", summary)
        atomic_json(root / "status.json", summary)
        return summary
    phase_reports = {}
    reserved_finalize = config["budgets_hours"]["finalize"] * 3600
    def execute_phase(name: str, specs: list[TrajectorySpec], ceiling: float) -> dict[str, Any]:
        entry = manifest["phases"].get(name)
        if entry is None:
            deadline = min(time.time() + 3600 * config["budgets_hours"][name], ceiling)
            entry = {"started_at_unix": time.time(), "deadline_unix": deadline}
            manifest["phases"][name] = entry
            atomic_json(manifest_path, manifest)
        report = run_phase(specs, raw, root, source_hash, config["workers"], entry["deadline_unix"], name, absolute)
        if name == "pilot":
            available_production = min(3600 * config["budgets_hours"]["production"],
                                       max(0., absolute - time.time() - reserved_finalize
                                           - 3600 * config["budgets_hours"]["audit"]))
            full = report.get("p75_full_trajectory_s")
            report["remaining_production_budget_s"] = available_production
            report["remaining_budget_capacity_rounded32"] = (int(available_production * config["workers"]
                                                                  / (1.25 * full)) // 32 * 32 if full else 0)
        phase_reports[name] = report
        atomic_json(root / (name + "_summary.json"), report)
        return report
    pilot = design_trajectories(config["seed"], config["pilot"]["trajectories"], constants,
                                prefix="pilot", cycles=config["production"]["cycles"])
    atomic_json(root / "designs" / "pilot_coverage.json", design_coverage(pilot, constants))
    if "audit" in manifest["phases"]:
        pilot_report = _completed_pilot_report(root, pilot, source_hash)
        phase_reports["pilot"] = pilot_report
    else:
        pilot_report = execute_phase("pilot", pilot, absolute - reserved_finalize - 3600 * config["budgets_hours"]["audit"])
    audits, audit_manifests = make_audits(config["seed"] + 1, constants,
                                        cases=config["audit"]["timestep_cases"],
                                        paired_cases=config["audit"]["paired_history_cases"],
                                        kc_cycles=config["audit"]["kc_cycles"],
                                        cycles=config["production"]["cycles"])
    for name, value in audit_manifests.items():
        atomic_json(root / "audits" / (name + "_manifest.json"), value)
    execute_phase("audit", audits, absolute - reserved_finalize)
    audit = audit_results(root, audit_manifests, config["force_resolution_tolerance"])
    selected_points = 64 if audit["low_resolution_passed"] else 128
    production_resolution_passed = audit["resolution_passed"]
    extended_audit = None
    if not audit["resolution_passed"] and all(row["complete"] for row in audit["resolution"]):
        # A 256-point production grid also needs a finer reference; it is never
        # accepted merely because the coarser 128-point grid failed.
        extra = []
        extended_manifests = json.loads(json.dumps(audit_manifests))
        for case in extended_manifests["timestep"]["cases"]:
            spec = next(item for item in audits if item.trajectory_id == case["fine_id"])
            fine_id = spec.group_id + "_p512"
            extra.append(dataclasses.replace(spec, trajectory_id=fine_id, points_per_cycle=512))
            case.update(low_id=case["coarse_id"], coarse_id=case["fine_id"], fine_id=fine_id)
        atomic_json(root / "audits" / "extended_timestep_manifest.json", extended_manifests["timestep"])
        execute_phase("audit", audits + extra, absolute - reserved_finalize)
        extended_audit = audit_results(root, extended_manifests, config["force_resolution_tolerance"])
        production_resolution_passed = extended_audit["resolution_passed"]
        selected_points = 256
    atomic_json(root / "audits" / "sampling_audit.json", audit)
    scales = estimate_time_scales(root, audit_manifests)
    atomic_json(root / "audits" / "time_scale_estimates.json", scales)
    failures = []
    acceptance_gaps = []
    if not production_resolution_passed:
        failures.append("physical_time_resolution_not_accepted")
    elif not audit["resolution_passed"]:
        acceptance_gaps.append("fixed_128_256_resolution_criterion_not_passed")
    if not audit["history_observable"]:
        failures.append("paired_history_signal_not_established")
    if not audit["kc_complete"]:
        failures.append("kc_reference_incomplete_or_not_periodic")
    durations = pilot_report["trajectory_seconds"]
    if not durations:
        failures.append("pilot_has_no_complete_trajectories")
    target = 0
    split_counts = {"train": 0, "validation": 0, "test": 0}
    if not failures:
        available = min(3600 * config["budgets_hours"]["production"], absolute - reserved_finalize - time.time())
        all_specs = design_trajectories(config["seed"] + 2, config["production"]["max_trajectories"],
                                        constants, points_per_cycle=selected_points,
                                        cycles=config["production"]["cycles"])
        all_specs = adapt_history_horizons(all_specs, scales["effective_time_scale_s"])
        nominal_steps = config["production"]["cycles"] * config["production"]["points_per_cycle"] + 1
        equivalent = np.cumsum([(s.cycles * s.points_per_cycle + 1) / nominal_steps for s in all_specs])
        timings = pilot_report["timings"]
        per_trajectory_failure_cost = timings["failure_elapsed_s"] / max(1, pilot_report["completed"])
        whole_cost = np.diff(np.r_[0., equivalent]) * (float(np.quantile(durations, .75)) + per_trajectory_failure_cost)
        if timings["p75_step_seconds"] is not None:
            component_cost = np.asarray([timings["p75_build_seconds"] + timings["p75_steady_initialization_seconds"]
                                         + s.cycles * s.points_per_cycle * timings["p75_step_seconds"]
                                         + per_trajectory_failure_cost for s in all_specs])
            whole_cost = np.maximum(whole_cost, component_cost)
        predicted_seconds = np.cumsum(whole_cost) * 1.25 / config["workers"]
        predicted = int(np.count_nonzero(predicted_seconds <= max(0., available)))
        target = predicted // 32 * 32
        if manifest.get("production_target") is None:
            manifest["production_target"] = target
            atomic_json(manifest_path, manifest)
        else:
            target = manifest["production_target"]
        specs = all_specs[:target]
        pilot_report["selected_resolution_points_per_cycle"] = selected_points
        pilot_report["adapted_production_target"] = target
        pilot_report["adapted_production_eta_s"] = float(predicted_seconds[target - 1]) if target else 0.
        pilot_report["production_estimate_method"] = "Conservative maximum of measured build/steady/transient cost and full-trajectory scaling, including failed-work cost and 25 percent margin"
        atomic_json(root / "pilot_summary.json", pilot_report)
        atomic_json(root / "designs" / "production.json", {"trajectories": [dataclasses.asdict(s) for s in specs]})
        atomic_json(root / "designs" / "production_coverage.json", design_coverage(specs, constants))
        production_report = execute_phase("production", specs, absolute - reserved_finalize)
        for spec in specs:
            if complete_record(root, spec, source_hash):
                split_counts[spec.split] += 1
        if production_report["completed"] < config["production"]["min_trajectories"]:
            acceptance_gaps.append("fewer_than_nominal_minimum_complete_trajectories")
        for split in ("train", "validation", "test"):
            if split_counts[split] == 0:
                failures.append("insufficient_" + split + "_trajectories")
        if any(not s.parameters.get("history_target_met", True) for s in specs):
            acceptance_gaps.append("some_history_horizons_limited_to_16_cycles")
    if scales["effective_time_scale_s"] is None:
        acceptance_gaps.append("thermal_decay_time_not_reliably_identified")
    complete_count = phase_reports.get("production", {}).get("completed", 0)
    data_ready = not failures and complete_count > 0
    state = "completed" if data_ready else "budget_exhausted" if time.time() >= absolute - reserved_finalize else "failed"
    summary = {"schema": RUN_SCHEMA, "state": state, "data_ready": data_ready,
               "readiness_failures": failures, "phase_counts": phase_reports,
               "acceptance_gaps": acceptance_gaps, "candidate_only": bool(acceptance_gaps),
               **scales,
               "production_target": target, "absolute_deadline_unix": absolute,
               "production_split_counts": split_counts,
               "finished_at_unix": time.time(), "elapsed_s": time.time() - manifest["started_at_unix"],
               "resolution": audit, "extended_refinement": extended_audit,
               "production_resolution_passed": production_resolution_passed,
               "selected_points_per_cycle": selected_points if production_resolution_passed else None}
    atomic_json(root / "sampling_summary.json", summary)
    atomic_json(root / "status.json", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    """Run the config-driven bounded sampler; failed gates return status 2."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--phase", choices=("smoke", "pipeline"), default="pipeline")
    args = parser.parse_args(argv)
    config = load_config(args.config.resolve())
    root = args.output_root.resolve()
    try:
        summary = run_pipeline(config, root, smoke=args.phase == "smoke")
    except BaseException as exc:
        failure = {"schema": RUN_SCHEMA, "state": "failed", "data_ready": False,
                   "readiness_failures": [type(exc).__name__ + ": " + str(exc)],
                   "finished_at_unix": time.time()}
        atomic_json(root / "sampling_summary.json", failure)
        atomic_json(root / "status.json", failure)
        raise
    print(json.dumps(summary), flush=True)
    return 0 if summary["state"] == "completed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
