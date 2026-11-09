"""Profile schema, actual THD stage semantics and runtime state isolation."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
import warnings

import numpy as np
import pytest

from ALB import BearingConfig, ConfigurationError, build_bearing
from ALB.config import ThermalConfig
from ALB.contracts import BearingInput, UnitSystem
from ALB.config.convergence import resolve_convergence
import ALB.config.convergence as profiles
from ALB.physics.thermal import solver
from ALB.physics.thermal.convergence import solve_strategy, _pressure_settings
from tools.reference.generate_thd_strategy_reference_v1 import inputs


def profile():
    return deepcopy(resolve_convergence("thd_robust_v1").profile)


def make_bearing(strategy=None):
    spec = inputs()["single"]["spec"]
    spec["thermal"]["convergence"] = profile() if strategy is None else strategy
    return build_bearing(BearingConfig(spec))


def calculate(bearing, x=1e-6):
    pad = bearing._runtime
    pad.input(BearingInput(displacement=np.array([x, -2e-6]),
                           velocity=np.array([3e-4, -4e-4]), time=0.0,
                           unit_system=UnitSystem.DIMENSIONAL))
    pad.evaluate()
    output = pad.output()
    return SimpleNamespace(force=output.force, convergence=pad.convergence_status)


@pytest.mark.parametrize("section", ["root", "pressure", "outer", "init", "diagnostics", "fallback"])
def test_unknown_nested_keys_are_rejected(section):
    value = profile()
    target = value if section == "root" else value["fallback"][0] if section == "fallback" else value[section]
    target["typo"] = 1
    with pytest.raises(ValueError, match="Unknown"):
        ThermalConfig(convergence=value)
    spec = inputs()["single"]["spec"]
    spec["thermal"]["convergence"] = value
    with pytest.raises(ConfigurationError, match="Unknown"):
        BearingConfig(spec)


@pytest.mark.parametrize("edit", [
    {"outer": {"method": "bad"}},
    {"outer": {"tol": float("nan")}},
    {"outer": {"max_iter": True}},
    {"outer": {"depth": 0}},
    {"outer": {"restart_on_cap": 1}},
    {"outer": {"step_cap_ratio": 1.0}},
    {"init": {"warm_start": "yes"}},
    {"diagnostics": {"eccentricity_warning": -0.1}},
])
def test_invalid_values_are_rejected(edit):
    value = profile()
    for section, fields in edit.items():
        value[section].update(fields)
    with pytest.raises(ValueError):
        ThermalConfig(convergence=value)


@pytest.mark.parametrize("fallback", [[{"relax": 0.3}], [{"heat_partition_steps": [0.3, 0.9]}], None])
def test_fallback_requires_outer_method_only(fallback):
    value = profile()
    value["fallback"] = fallback
    with pytest.raises(ValueError):
        ThermalConfig(convergence=value)


def test_missing_profile_and_conflicts():
    with pytest.raises(ValueError, match="Unknown convergence profile"):
        ThermalConfig(convergence="not_a_profile")
    with pytest.raises(ValueError, match="heat_partition_steps"):
        ThermalConfig(convergence=profile(), heat_partition_steps=(0.9,))
    with pytest.raises(ValueError, match="iter_method"):
        ThermalConfig(convergence=profile(), iter_method="newton")


def test_name_search_order_and_canonical_hash(tmp_path, monkeypatch):
    value = profile()
    repo = tmp_path / "repo.json5"
    env = tmp_path / "env.json5"
    repo.write_text(json.dumps({"profiles": {"named": value}}), encoding="utf-8")
    monkeypatch.setattr(profiles, "PROFILE_PATH", repo)
    monkeypatch.setenv("ALB_CONVERGENCE_PROFILES", str(env))
    original = resolve_convergence("named")
    assert original.source == str(repo.resolve())
    override = deepcopy(value)
    override["outer"]["relax"] = 0.4
    env.write_text(json.dumps({"profiles": {"named": override}}), encoding="utf-8")
    actual = resolve_convergence("named")
    assert actual.source == str(env.resolve())
    assert actual.profile["outer"]["relax"] == 0.4
    canonical = json.dumps(actual.profile, sort_keys=True, separators=(",", ":"), allow_nan=False)
    assert actual.sha256 == hashlib.sha256(canonical.encode()).hexdigest()
    assert actual.sha256 != original.sha256
    env.write_text("// Whitespace is not part of the effective identity.\n"
                   + json.dumps({"profiles": {"named": override}}, indent=4), encoding="utf-8")
    assert resolve_convergence("named").sha256 == actual.sha256
    env.write_text('{"profiles": {}}', encoding="utf-8")
    assert resolve_convergence("named").sha256 == original.sha256
    repo.unlink()
    with pytest.raises(ValueError, match="Unknown convergence profile"):
        resolve_convergence("named")


def test_diagnostics_pressure_restore_and_isothermal_isolation():
    bearing = make_bearing()
    pad = bearing._runtime
    before = pad.bearing.max_iter, pad.bearing.main_model._error_set
    result = calculate(bearing)
    assert result.convergence.converged
    last = pad._last_thermal
    diagnostic = pad.result_snapshot().metadata["thermal_diagnostics"]
    for key in ("strategy_profile", "strategy_profile_sha256", "strategy_stage",
                "strategy_stages", "strategy_total_iterations", "force_change_last",
                "eccentricity", "eccentricity_over_limit"):
        actual = diagnostic[key]
        if key == "strategy_stages":
            actual = [dict(stage) for stage in actual]
        assert actual == last[key]
    assert last["strategy_profile_sha256"] == resolve_convergence(profile()).sha256
    assert (pad.bearing.max_iter, pad.bearing.main_model._error_set) == before
    spec = inputs()["single"]["spec"]
    spec["thermal"] = None
    iso = build_bearing(BearingConfig(spec))
    iso_before = iso._runtime.max_iter, iso._runtime.main_model._error_set
    calculate(iso)
    assert (iso._runtime.max_iter, iso._runtime.main_model._error_set) == iso_before
    with pytest.raises(RuntimeError, match="injected"):
        with _pressure_settings(pad.bearing, profile()["pressure"]):
            assert pad.bearing.max_iter == 200
            assert pad.bearing.main_model._error_set == 1e-10
            raise RuntimeError("injected")
    assert (pad.bearing.max_iter, pad.bearing.main_model._error_set) == before


def test_config_and_pressure_restore_after_stage_exception(monkeypatch):
    bearing = make_bearing()
    pad = bearing._runtime
    state = (pad.config.relax, pad.config.tol, pad.config.max_iter,
             pad.config.miu_update_max_ratio, pad.bearing.max_iter, pad.bearing.main_model._error_set)
    def fail(*args, **kwargs):
        raise RuntimeError("injected")
    monkeypatch.setattr(pad, "_solve_coupled_anderson", fail)
    with pytest.raises(RuntimeError, match="injected"):
        pad._solve_coupled()
    assert state == (pad.config.relax, pad.config.tol, pad.config.max_iter,
                     pad.config.miu_update_max_ratio, pad.bearing.max_iter, pad.bearing.main_model._error_set)


def test_warm_start_checkpoint_failure_and_owner_reset():
    bearing = make_bearing()
    pad = bearing._runtime
    calculate(bearing)
    warm = pad._strategy_last_field.copy()
    token = pad.checkpoint()
    expected = calculate(bearing, 1.2e-6)
    expected_field = pad._strategy_last_field.copy()
    pad.restore(token)
    assert pad._strategy_last_field.tobytes() == warm.tobytes()
    actual = calculate(bearing, 1.2e-6)
    assert np.asarray(actual.force).tobytes() == np.asarray(expected.force).tobytes()
    assert pad._strategy_last_field.tobytes() == expected_field.tobytes()
    pad._convergence_profile.profile["outer"]["max_iter"] = 1
    pad._convergence_profile.profile["fallback"] = []
    failed = calculate(bearing, 4e-6)
    assert not failed.convergence.converged
    assert pad._strategy_last_field.tobytes() == expected_field.tobytes()
    assert pad._last_thermal["strategy_stage"] == "best_field"
    pad._reset_for_owner()
    assert pad._strategy_last_field is None


def test_eccentricity_warning_once_per_object_even_after_restore_and_reset():
    value = profile()
    value["diagnostics"]["eccentricity_warning"] = 0.001
    bearing = make_bearing(value)
    pad = bearing._runtime
    token = pad.checkpoint()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        calculate(bearing)
        e = pad._last_thermal["eccentricity"]
        assert 0.001 < e < 0.9
        pad.restore(token)
        calculate(bearing)
        pad._reset_for_owner()
        calculate(bearing)
    assert sum("THD eccentricity" in str(w.message) for w in caught) == 1
    assert pad._last_thermal["eccentricity_over_limit"]


def synthetic(monkeypatch, mapping):
    """Use the production Anderson loop with a deterministic nonlinear map."""
    monkeypatch.setattr(solver, "_build_film_grid", lambda model: {})
    runtime = SimpleNamespace()
    runtime.config = SimpleNamespace(adaptive_damp=None, tol=1e-9, miu_max=100.,
                                     miu_min=0., miu_update="log")
    runtime._miu0 = 0.05
    model = SimpleNamespace(nodes={0: None})
    runtime.bearing = SimpleNamespace(main_model=model, calc_is_finished=lambda: True)
    runtime._apply_miu_ratio_to_nodes = lambda field: setattr(runtime, "field", field.copy())
    runtime._sync_reference_film_args = lambda: None
    runtime._collect_orifice_info = lambda: None
    runtime._get_thermal_viscosity = lambda field, mean, mesh: field
    runtime.bearing._solve_raw = lambda: {"force": np.array([runtime.field.sum(), 0.])}
    runtime.thermal_model = SimpleNamespace(
        build_mesh=lambda *args: {}, update_pressure_gradients=lambda *args: None,
        solve=lambda *args, **kwargs: {"temperature": mapping(runtime.field), "energy_residual": 0.})
    runtime._thermal_target_from_solution = lambda thermal, mesh: (
        thermal["temperature"], None, thermal["temperature"])

    def build(hydro, thermal, mesh, temp, temp_nd, field, mean, relax, **kwargs):
        runtime._last_thermal = dict(kwargs["direct_diagnostics"], iterations=kwargs["n_iter"])
        return {"viscosity_field": field.copy(), "thermal_converged": kwargs["converged"],
                "thermal_diagnostics": dict(kwargs["direct_diagnostics"])}
    runtime._build_coupled_result = build
    return runtime


def test_restart_on_cap_clears_secants_and_solves_nonlinear_map(monkeypatch):
    mapping = lambda field: np.exp(0.6 * np.log(field) + 0.5 + 0.1 * np.tanh(np.log(field)))
    stage = profile()["outer"]
    stage.update(max_iter=100, tol=1e-9)
    runtime = synthetic(monkeypatch, mapping)
    result = solver.NodimThermalHydroBearing._solve_coupled_anderson(
        runtime, stage, None, False, None, "direct", lambda *args: None)
    assert result["thermal_converged"]
    history = runtime._last_thermal["residual_history"]
    assert any(item.get("restarted_on_cap") for item in history)
    for previous, current in zip(history, history[1:]):
        if previous.get("restarted_on_cap") and current["step_type"] != "accept":
            assert current["step_type"] == "relaxed"
    stage["restart_on_cap"] = False
    other = synthetic(monkeypatch, mapping)
    solver.NodimThermalHydroBearing._solve_coupled_anderson(
        other, stage, None, False, None, "direct", lambda *args: None)
    assert any(b["step_type"] == "anderson" for a, b in zip(
        other._last_thermal["residual_history"], other._last_thermal["residual_history"][1:])
        if a.get("capped_nodes", 0))


def test_zero_iteration_evaluation_never_claims_convergence(monkeypatch):
    runtime = synthetic(monkeypatch, lambda field: field)
    stage = profile()["outer"]
    stage["max_iter"] = 0
    result = solver.NodimThermalHydroBearing._solve_coupled_anderson(
        runtime, stage, np.array([0.2]), False, None, "direct", lambda *args: None)
    assert not result["thermal_converged"]
    assert runtime._last_thermal["fixed_point_residual"] == 0.
    assert runtime._last_thermal["iterations"] == 0

@pytest.mark.parametrize("fallback_succeeds", [False, True])
def test_fallback_uses_best_field_and_restores_stage_options(fallback_succeeds):
    value = profile()
    value["diagnostics"]["record_force"] = False
    value["fallback"] = [{"method": "picard", "relax": 0.3, "max_iter": 3, "tol": 5e-4}]
    cfg = SimpleNamespace(relax=0.5, tol=1e-6, max_iter=60,
                          miu_update_max_ratio=None, args_nodim=True)
    runtime = SimpleNamespace(config=cfg, _convergence_profile=resolve_convergence(value),
                              _strategy_last_field=None, _strategy_eccentricity_warned=False,
                              _pending_input=None)
    runtime.bearing = SimpleNamespace(max_iter=60, main_model=SimpleNamespace(
        nodes={0: None}, _error_set=1e-6, args={"e": 0.1}))
    calls = []

    def publish(field, defect, iterations, converged):
        runtime._last_thermal = dict(iterations=iterations, fixed_point_residual=defect)
        return dict(viscosity_field=np.array([field]), thermal_converged=converged,
                    thermal_diagnostics={})

    def anderson(stage, start, transient, previous, used, track, force):
        calls.append(("anderson", stage["max_iter"]))
        if stage["max_iter"] == 0:
            np.testing.assert_array_equal(start, [0.04])
            return publish(0.04, 0.1, 0, False)
        track(0.4, np.array([0.03]))
        track(0.8, np.array([0.07]))
        return publish(0.07, 0.8, 4, False)

    def picard(**kwargs):
        np.testing.assert_array_equal(kwargs["initial_miu_field"], [0.03])
        assert (cfg.relax, cfg.max_iter, cfg.tol) == (0.3, 3, 5e-4)
        kwargs["_strategy_tracker"](0.1, np.array([0.04]))
        return publish(0.08, 0.5, 3, fallback_succeeds)

    runtime._solve_coupled_anderson = anderson
    runtime._solve_coupled_fixed_point = picard
    result = solve_strategy(runtime)
    assert result["thermal_converged"] == fallback_succeeds
    assert runtime._last_thermal["strategy_total_iterations"] == 7
    assert (cfg.relax, cfg.tol, cfg.max_iter, cfg.miu_update_max_ratio) == (0.5, 1e-6, 60, None)
    assert (runtime.bearing.max_iter, runtime.bearing.main_model._error_set) == (60, 1e-6)
    assert runtime._last_thermal["force_change_last"] is None
    if fallback_succeeds:
        assert runtime._last_thermal["strategy_stage"] == "fallback1_picard"
        np.testing.assert_array_equal(runtime._strategy_last_field, [0.08])
        assert calls == [("anderson", 100)]
    else:
        assert runtime._last_thermal["strategy_stage"] == "best_field"
        assert runtime._strategy_last_field is None
        np.testing.assert_array_equal(result["viscosity_field"], [0.04])


def test_growth_restart_is_recorded_for_a_nonlinear_map(monkeypatch):
    stage = profile()["outer"]
    stage.update(restart_growth=1.05)
    mapping = lambda field: np.exp(0.7 * np.sin(4 * np.log(field)) - 0.5 * np.log(field))
    runtime = synthetic(monkeypatch, mapping)
    solver.NodimThermalHydroBearing._solve_coupled_anderson(
        runtime, stage, None, False, None, "direct", lambda *args: None)
    assert any(item["step_type"] == "restart_growth"
               for item in runtime._last_thermal["residual_history"])


def test_transient_strategy_checkpoint_restores_temperature_and_warm_field():
    spec = inputs()["single"]["spec"]
    spec["thermal"].update(convergence=profile(), transient_enabled=True)
    bearing = build_bearing(BearingConfig(spec))
    pad = bearing._runtime
    assert calculate(bearing).convergence.converged
    token = pad.checkpoint()
    previous = pad._temperature_prev.copy()
    warm = pad._strategy_last_field.copy()
    expected = calculate(bearing, 1.2e-6)
    temperature = pad._temperature_prev.copy()
    expected_warm = pad._strategy_last_field.copy()
    assert expected.convergence.converged
    pad.restore(token)
    assert pad._temperature_prev.tobytes() == previous.tobytes()
    assert pad._strategy_last_field.tobytes() == warm.tobytes()
    actual = calculate(bearing, 1.2e-6)
    assert np.asarray(actual.force).tobytes() == np.asarray(expected.force).tobytes()
    assert pad._temperature_prev.tobytes() == temperature.tobytes()
    assert pad._strategy_last_field.tobytes() == expected_warm.tobytes()
