"""Freeze the unmodified THD single point and four-pad short trajectory."""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path
import numpy as np
import scipy

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import ALB
from tools.reference.generate_coupling_staggered_pre_0_4_7_reference import thermal_liquid_spec

JSON_PATH = ROOT / "refs/thd_strategy_null_reference_v1.json"
NPZ_PATH = ROOT / "refs/thd_strategy_null_reference_v1.npz"


def inputs():
    """Return self-contained cases independent of mutable paper settings."""
    single = thermal_liquid_spec(False)
    single["thermal"].update(miu_update="log", miu_update_max_ratio=1.2)
    active = json.loads((ROOT / "refs/mesh_independence_legacy_reference_v1.json")
                        .read_text(encoding="utf-8"))["derived_spec"]
    active["thermal"].update(heat_partition_steps=None, k_lub=0.13, miu_max=2.0)
    active["control"].update(mode="pid", gains={"kp": 0.3, "ki": 0.0, "kd": 0.3},
                             reference_position=[0.0, 0.0])
    samples = [dict(displacement=[-24e-6 + i * 1e-6, -36e-6 - i * 0.5e-6],
                    velocity=[1e-3, -0.5e-3], time=i * 0.001) for i in range(4)]
    return {"single": {"spec": single, "samples": [dict(displacement=[1e-6, -2e-6],
             velocity=[3e-4, -4e-4], time=0.0)]},
            "active": {"spec": active, "samples": samples}}


def capture(cases=None, *, explicit_null=False):
    """Capture forces, fields, convergence and complete direct diagnostics."""
    cases = json.loads(json.dumps(inputs() if cases is None else cases))
    arrays, states = {}, {}
    for name, case in cases.items():
        if explicit_null:
            case["spec"]["thermal"]["convergence"] = None
        bearing = ALB.build_bearing(ALB.BearingConfig(case["spec"]))
        records = []
        for index, sample in enumerate(case["samples"]):
            result = bearing.calculate(**sample)
            prefix = f"{name}.{index}"
            arrays[prefix + ".force"] = np.asarray(result.force).copy()
            pads = getattr(bearing._runtime, "_pads", [bearing._runtime])
            record = {"converged": result.convergence.converged, "pads": []}
            for i, pad in enumerate(pads):
                for field in ("temperature_field", "viscosity_field_grid", "pressure_field"):
                    arrays[f"{prefix}.pad{i}.{field}"] = np.asarray(
                        pad.post_process.postprocess_result[field]).copy()
                arrays[f"{prefix}.pad{i}.viscosity"] = pad._last_thermal["viscosity_field"].copy()
                record["pads"].append({key: value for key, value in pad._last_thermal.items()
                                      if key not in {"viscosity_field", "newton_residual"}})
            records.append(record)
        states[name] = records
    return states, arrays


def main():
    """Write a new reference pair only; never replace an existing baseline."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, default=JSON_PATH)
    parser.add_argument("--npz", type=Path, default=NPZ_PATH)
    args = parser.parse_args()
    if args.json.exists() or args.npz.exists():
        raise FileExistsError("Advance the reference version; do not overwrite it")
    states, arrays = capture()
    np.savez(args.npz, **arrays)
    payload = {"schema": "alb.thd-strategy-null-reference.v1", "cases": inputs(),
               "states": states, "generated_at_utc": datetime.now(timezone.utc).isoformat(),
               "source_sha256": {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                   for name in ("ALB/physics/thermal/solver.py", "ALB/dynamics/predictor_corrector.py")},
               "environment": {"python": platform.python_version(), "numpy": np.__version__,
                               "scipy": scipy.__version__},
               "npz_sha256": hashlib.sha256(args.npz.read_bytes()).hexdigest(),
               "arrays": {key: list(value.shape) for key, value in arrays.items()}}
    args.json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Frozen {len(arrays)} arrays: {args.json}")


if __name__ == "__main__":
    main()
