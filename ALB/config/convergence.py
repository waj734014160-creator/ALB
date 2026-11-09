"""Strict THD convergence profiles, independent of thermal runtime state."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import math
from numbers import Integral, Real
import os
from pathlib import Path
from typing import Any

PROFILE_PATH = Path(__file__).resolve().parents[2] / "paper_config/convergence.json5"
_OUTER_KEYS = {"method", "depth", "relax", "tol", "max_iter", "step_cap_ratio",
               "restart_on_cap", "restart_growth"}
_OUTER_DEFAULTS = {"depth": 5, "step_cap_ratio": None,
                   "restart_on_cap": False, "restart_growth": None}


@dataclass(frozen=True)
class ResolvedConvergence:
    """Validated independent profile and SHA-256 of its canonical effective mapping."""

    name: str
    profile: dict[str, Any]
    sha256: str
    source: str | None


def _mapping(value: Any, allowed: set[str], path: str,
             required: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{path} must be a mapping")
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"Unknown {path} field(s): {', '.join(sorted(map(str, unknown)))}")
    missing = (required or set()) - set(value)
    if missing:
        raise ValueError(f"Missing {path} field(s): {', '.join(sorted(missing))}")
    return dict(value)


def _number(value: Any, path: str, *, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{path} must be a real number")
    result = float(value)
    if not math.isfinite(result) or result <= minimum:
        raise ValueError(f"{path} must be finite and > {minimum}")
    return result


def _integer(value: Any, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < 1:
        raise ValueError(f"{path} must be an integer >= 1")
    return int(value)


def _boolean(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{path} must be a bool")
    return value


def _outer(value: Any, path: str, *, partial: bool = False) -> dict[str, Any]:
    required = {"method"} if partial else {"method", "relax", "tol", "max_iter"}
    stage = _mapping(value, _OUTER_KEYS, path, required)
    if not partial:
        stage = {**_OUTER_DEFAULTS, **stage}
    if stage["method"] not in ("picard", "anderson"):
        raise ValueError(f"{path}.method must be picard or anderson")
    for key in ("depth", "max_iter"):
        if key in stage:
            stage[key] = _integer(stage[key], f"{path}.{key}")
    for key in ("relax", "tol"):
        if key in stage:
            stage[key] = _number(stage[key], f"{path}.{key}")
    for key in ("step_cap_ratio", "restart_growth"):
        if key in stage and stage[key] is not None:
            stage[key] = _number(stage[key], f"{path}.{key}", minimum=1.0)
    if "restart_on_cap" in stage:
        stage["restart_on_cap"] = _boolean(stage["restart_on_cap"], path + ".restart_on_cap")
    return stage


def normalize_convergence_profile(value: Any) -> dict[str, Any]:
    """Validate all nested keys/types and return canonical, independent values.

    A complete mapping supplies pressure, outer, init, fallback and diagnostics.
    Optional outer controls default to depth=5, no cap, and no restart. Fallback
    entries require a method and inherit every omitted field from outer.
    """
    keys = {"pressure", "outer", "init", "fallback", "diagnostics"}
    profile = _mapping(value, keys, "convergence", keys)
    pressure = profile["pressure"]
    if pressure is not None:
        keys_p = {"solver_tolerance", "max_iterations"}
        pressure = _mapping(pressure, keys_p, "convergence.pressure", keys_p)
        pressure["solver_tolerance"] = _number(pressure["solver_tolerance"],
                                               "convergence.pressure.solver_tolerance")
        pressure["max_iterations"] = _integer(pressure["max_iterations"],
                                               "convergence.pressure.max_iterations")
    init = _mapping(profile["init"], {"warm_start"}, "convergence.init", {"warm_start"})
    init["warm_start"] = _boolean(init["warm_start"], "convergence.init.warm_start")
    diagnostics = _mapping(profile["diagnostics"], {"record_force", "eccentricity_warning"},
                           "convergence.diagnostics", {"record_force"})
    diagnostics["record_force"] = _boolean(diagnostics["record_force"],
                                            "convergence.diagnostics.record_force")
    limit = diagnostics.get("eccentricity_warning")
    diagnostics["eccentricity_warning"] = (
        None if limit is None else _number(limit, "convergence.diagnostics.eccentricity_warning"))
    fallback = profile["fallback"]
    if not isinstance(fallback, list):
        raise ValueError("convergence.fallback must be a list")
    return {"pressure": pressure, "outer": _outer(profile["outer"], "convergence.outer"),
            "init": init, "fallback": [_outer(item, f"convergence.fallback[{i}]", partial=True)
                                      for i, item in enumerate(fallback)],
            "diagnostics": diagnostics}


def resolve_convergence(value: Any) -> ResolvedConvergence | None:
    """Resolve null, a complete mapping or a profile name; never use legacy silently.

    Names search ALB_CONVERGENCE_PROFILES first, then the repository paper_config.
    Missing files/names advance to the next source. Malformed files raise errors.
    The hash covers normalized effective values, not JSON5 whitespace or comments.
    """
    if value is None:
        return None
    source = None
    name = "inline"
    if isinstance(value, str):
        if not value.strip():
            raise ValueError("convergence profile name must not be empty")
        name = value
        env = os.environ.get("ALB_CONVERGENCE_PROFILES")
        paths = ([Path(env).expanduser()] if env else []) + [PROFILE_PATH]
        for path in paths:
            if not path.is_file():
                continue
            # json5 is optional: import it only when a profile file is read, so
            # importing ALB never requires it.
            import json5

            payload = json5.loads(path.read_text(encoding="utf-8"), allow_duplicate_keys=False)
            document = _mapping(payload, {"profiles"}, str(path), {"profiles"})
            profiles = document["profiles"]
            if not isinstance(profiles, Mapping):
                raise ValueError(f"{path}: profiles must be a mapping")
            if name in profiles:
                value = profiles[name]
                source = str(path.resolve())
                break
        else:
            raise ValueError(f"Unknown convergence profile {name!r}; searched: "
                             + ", ".join(map(str, paths)))
    profile = normalize_convergence_profile(value)
    canonical = json.dumps(profile, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return ResolvedConvergence(name, profile, hashlib.sha256(canonical.encode("utf-8")).hexdigest(), source)


def validate_thermal_convergence(value: Any, *, heat_partition_steps: Any = None,
                                 iter_method: str = "direct") -> ResolvedConvergence | None:
    """Validate the strategy's exclusive ownership of the direct outer iteration."""
    if value is not None and heat_partition_steps is not None:
        raise ValueError("convergence requires heat_partition_steps=null")
    if value is not None and iter_method != "direct":
        raise ValueError("convergence requires iter_method='direct'")
    return resolve_convergence(value)
