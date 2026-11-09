"""Stage orchestration for opt-in direct THD convergence profiles."""
from __future__ import annotations

from contextlib import contextmanager
import warnings
import numpy as np


@contextmanager
def _pressure_settings(bearing, pressure):
    """Change only the live Reynolds controls, restoring them even on failure."""
    if pressure is None:
        yield
        return
    model = bearing.main_model
    saved = (bearing.max_iter, model._error_set)
    try:
        bearing.max_iter = pressure["max_iterations"]
        model._error_set = pressure["solver_tolerance"]
        yield
    finally:
        bearing.max_iter, model._error_set = saved


def _eccentricity(runtime):
    """Measure the current input in clearance units, independently of pad angle."""
    dto = runtime._pending_input
    if dto is not None:
        xy = np.asarray(dto.displacement, dtype=float)
        scale = 1.0 if runtime.config.args_nodim else float(runtime.bearing.main_model.args["c"])
        return float(np.linalg.norm(xy) / scale)
    # Direct private solves may be called after the film geometry was prepared.
    return float(runtime.bearing.main_model.args.get("e", 0.0))


def solve_strategy(runtime, *, transient=False, temperature_prev=None,
                   solver_used="direct", initial_miu_field=None):
    """Run ordered stages and publish diagnostics without changing thermal defaults.

    The standalone Picard/no-fallback profile keeps the legacy final iterate,
    including failed solves, to support exact archival replay. Other failures
    publish a fresh evaluation of the best visited field with a false flag.
    Only converged fields can enter the next sample's warm-start cache.
    """
    resolved = runtime._convergence_profile
    profile = resolved.profile
    cfg = runtime.config
    outer = profile["outer"]
    saved = {key: getattr(cfg, key) for key in
             ("relax", "tol", "max_iter", "miu_update_max_ratio")}
    best = {"defect": float("inf"), "field": None}
    stages = []
    record_force = profile["diagnostics"]["record_force"]

    def track(defect, field):
        if best["field"] is None or defect < best["defect"]:
            best.update(defect=float(defect), field=np.asarray(field, dtype=float).copy())

    def record(label, result):
        last = runtime._last_thermal
        stages.append({"stage": label, "iterations": int(last["iterations"]),
                       "converged": bool(result["thermal_converged"]),
                       "defect": float(last["fixed_point_residual"])})

    def run(stage, start):
        cfg.relax, cfg.tol, cfg.max_iter = stage["relax"], stage["tol"], stage["max_iter"]
        cfg.miu_update_max_ratio = stage["step_cap_ratio"]
        if stage["method"] == "picard":
            forces = [] if record_force else None
            result = runtime._solve_coupled_fixed_point(
                transient=transient, temperature_prev=temperature_prev,
                solver_used=solver_used, initial_miu_field=start,
                _strategy_tracker=track if profile["fallback"] else None,
                _strategy_forces=forces,
            )
            track(runtime._last_thermal["fixed_point_residual"], result["viscosity_field"])
            change = None
            if forces is not None and len(forces) >= 2:
                change = float(np.linalg.norm(forces[-1] - forces[-2])
                               / max(np.linalg.norm(forces[-1]), 1e-30))
            runtime._last_thermal["force_change_last"] = change
            result["thermal_diagnostics"]["force_change_last"] = change
            return result
        return runtime._solve_coupled_anderson(
            stage, start, transient, temperature_prev, solver_used, track, record_force)

    start = initial_miu_field
    warm = runtime._strategy_last_field
    if start is None and profile["init"]["warm_start"] and warm is not None:
        if warm.size == len(runtime.bearing.main_model.nodes):
            start = warm
    eccentricity = _eccentricity(runtime)
    warning_limit = profile["diagnostics"]["eccentricity_warning"]
    over_limit = warning_limit is not None and eccentricity > warning_limit
    if over_limit and not runtime._strategy_eccentricity_warned:
        runtime._strategy_eccentricity_warned = True
        warnings.warn(f"THD eccentricity {eccentricity:.8g} exceeds {warning_limit:.8g}",
                      RuntimeWarning, stacklevel=3)
    final_label = "primary"
    try:
        with _pressure_settings(runtime.bearing, profile["pressure"]):
            final = run(outer, start)
            record("primary", final)
            for index, override in enumerate(profile["fallback"], 1):
                if final["thermal_converged"]:
                    break
                stage = {**outer, **override}
                final_label = f"fallback{index}_{stage['method']}"
                final = run(stage, best["field"])
                record(final_label, final)
            if not final["thermal_converged"]:
                # Archival Picard has no best-field selection in the prototype.
                legacy_picard = outer["method"] == "picard" and not profile["fallback"]
                if not legacy_picard:
                    cfg.tol = outer["tol"]
                    final = runtime._solve_coupled_anderson(
                        {**outer, "max_iter": 0}, best["field"], transient,
                        temperature_prev, solver_used, lambda defect, field: None, record_force)
                    final_label = "best_field"
                    record(final_label, final)
    finally:
        for key, value in saved.items():
            setattr(cfg, key, value)
    if final["thermal_converged"]:
        runtime._strategy_last_field = np.asarray(final["viscosity_field"], dtype=float).copy()
    diagnostics = dict(
        strategy_profile=resolved.name, strategy_profile_sha256=resolved.sha256,
        strategy_stage=final_label, strategy_stages=stages,
        strategy_total_iterations=sum(stage["iterations"] for stage in stages),
        force_change_last=runtime._last_thermal.get("force_change_last"),
        eccentricity=eccentricity, eccentricity_over_limit=bool(over_limit),
    )
    runtime._last_thermal.update(diagnostics)
    final["thermal_diagnostics"].update(diagnostics)
    return final
