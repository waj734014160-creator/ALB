"""Real solver parity, mesh snapshots, and safe cancellation boundaries."""

import numpy as np
import pytest

import ALB
from ALB.api.capture import OutputCapturePolicy, capture_runtime
from ALB.api.errors import OperationCancelled
from ALB.dynamics import Ros2Options
from tests._support.simulation_0_4_6 import (
    TIME_STEP, liquid_config, pid_config, simulation_config,
)
from tools.reference.generate_coupling_staggered_pre_0_4_7_reference import (
    thermal_liquid_spec, multi_pad_spec,
)


def test_single_capture_is_detached_and_default_result_unchanged(tmp_path):
    config = liquid_config()
    plain = ALB.build_bearing(config).calculate(displacement=(1e-6, 0.), time=0.)
    bearing = ALB.build_bearing(config, output_capture=OutputCapturePolicy())
    result = bearing.calculate(displacement=(1e-6, 0.), time=0.)
    np.testing.assert_array_equal(result.force, plain.force)
    assert set(result.details.values) == set(plain.details.values) | {"captured"}
    field = result.details.values["captured"]["pads"]["pad"]["fields"]["pressure"]
    np.testing.assert_array_equal(field["values"], plain.pressure.reshape(-1))
    assert field["coordinates"].shape == (len(field["values"]), 2)
    assert field["cells"].max() < len(field["values"])
    assert field["unit"] == "Pa"
    with pytest.raises(ValueError):
        field["values"][0] = 1.
    first = field["values"].copy()
    bearing.calculate(displacement=(2e-6, 0.), time=TIME_STEP)
    np.testing.assert_array_equal(field["values"], first)
    manifest = result.write(tmp_path / "result")
    assert any("captured" in item.path and item.path.endswith(".npy") for item in manifest.artifacts)


def test_thermal_capture_uses_native_mesh_and_physical_units():
    config = ALB.BearingConfig(thermal_liquid_spec(False))
    plain = ALB.build_bearing(config).calculate(displacement=(1e-6, 0.), time=0.)
    bearing = ALB.build_bearing(config, output_capture=OutputCapturePolicy())
    result = bearing.calculate(displacement=(1e-6, 0.), time=0.)
    np.testing.assert_array_equal(result.force, plain.force)
    fields = result.details.values["captured"]["pads"]["pad"]["fields"]
    assert set(fields) == {"pressure", "film_thickness", "temperature", "viscosity"}
    temperature = fields["temperature"]
    assert temperature["unit"] == "degC"
    assert temperature["coordinate_units"] == ("m", "m")
    assert len(temperature["values"]) == len(temperature["coordinates"])
    assert fields["viscosity"]["unit"] == "Pa*s"
    telemetry = result.details.values["captured"]["telemetry"]["pad"]
    np.testing.assert_array_equal(telemetry["thermal_t_eff"],
                                  [bearing._runtime.result_snapshot().values["t_eff"]])
    assert telemetry["units"]["thermal_t_eff"] == "degC"
    assert telemetry["unit"] == "degC"
    np.testing.assert_array_equal(fields["pressure"]["values"],
                                  bearing._runtime.bearing.main_model.latest_result * bearing._runtime.bearing.main_model.args["ps"])


def test_capture_omits_effective_temperature_when_not_published():
    bearing = ALB.build_bearing(liquid_config(),
                                output_capture=OutputCapturePolicy(fields=("thermal_t_eff",)))
    result = bearing.calculate(displacement=(0., 0.), time=0.)
    captured = result.details.values["captured"]
    assert not captured["telemetry"]
    assert "thermal_t_eff" in captured["unavailable"]


@pytest.mark.parametrize("mesh_type,order", [("triangular", 1), ("triangular", 2),
                                             ("quadrilateral", 1), ("quadrilateral", 2)])
def test_explicit_fields_keep_every_native_dof(mesh_type, order):
    from tests.unit.physics.test_explicit_film_discretization import _base_config

    config = _base_config().with_overrides({
        "film.mesh_type": mesh_type, "film.element_order": order,
        "film.circumferential_elements": 4, "film.axial_elements": 3,
        "thermal.heat_partition": 0.1, "thermal.heat_partition_steps": [0.1],
        "restrictors.flow_projection": "element_shape",
    })
    bearing = ALB.build_bearing(config, output_capture=OutputCapturePolicy())
    result = bearing.calculate(displacement=(0., 0.), time=0., spool=(0.1, 0.1))
    for pad in result.details.values["captured"]["pads"].values():
        fields = pad["fields"]
        assert len(fields["pressure"]["values"]) == len(fields["temperature"]["values"])
        for field in fields.values():
            assert field["coordinates"].shape == (len(field["values"]), 2)
            assert field["cells"].max() < len(field["values"])


@pytest.mark.parametrize("integrator", ["staggered", "predictor_corrector", "ros2"])
def test_capture_keeps_exact_trajectory_and_committed_samples(integrator, tmp_path):
    options = {"integrator": integrator}
    if integrator == "ros2":
        options["ros2"] = Ros2Options(jacobian_refresh=1)
    plain = ALB.build_simulation(simulation_config(pid_config(2 * TIME_STEP), steps=3, **options)).run()
    simulation = ALB.build_simulation(simulation_config(
        pid_config(2 * TIME_STEP), steps=3, output_capture=OutputCapturePolicy(), **options,
    ))
    result = simulation.run()
    np.testing.assert_array_equal(result.rotor_displacement, plain.rotor_displacement)
    np.testing.assert_array_equal(result.bearing_force, plain.bearing_force)
    assert not plain.captured
    assert "captured" not in plain.as_bundle().values
    assert [item.metadata["step_index"] for item in result.captured] == [0, 1, 2, 3]
    assert all(not item.values["mounts"]["mount_0"]["pads"] for item in result.captured[:-1])
    final = result.captured[-1].values["mounts"]["mount_0"]
    assert len(final["pads"]) == 4
    telemetry = final["telemetry"]["pad"]
    assert telemetry["spool"].shape == (2,)
    assert telemetry["control_command"].shape == (2,)
    if integrator == "ros2":
        integrator_runtime = simulation._coupling._ros2
        model = integrator_runtime.models[0]
        np.testing.assert_array_equal(telemetry["spool"], model.spool(integrator_runtime._state[integrator_runtime._slices[0]]))
        for pad in final["pads"].values():
            assert "pressure" in pad["fields"]
        displacement, velocity = integrator_runtime._node_kinematics(integrator_runtime._state, 0)
        model.probe(displacement, velocity, float(result.time[-1]),
                    integrator_runtime._state[integrator_runtime._slices[0]])
        accepted_fields = capture_runtime(model.bearing, ("pressure",))
        for key, pad in final["pads"].items():
            np.testing.assert_array_equal(pad["fields"]["pressure"]["values"],
                                          accepted_fields.values["pads"][key]["fields"]["pressure"]["values"])
    result.write(tmp_path / integrator)


def test_field_and_telemetry_sampling_are_independent():
    result = ALB.build_simulation(simulation_config(pid_config(None), steps=4,
        output_capture=OutputCapturePolicy(field_downsample=3, telemetry_downsample=2))).run()
    assert [item.metadata["step_index"] for item in result.captured] == [0, 2, 3, 4]
    assert [item.metadata["step_index"] for item in result.captured
            if item.values["mounts"]["mount_0"]["pads"]] == [0, 3, 4]
    assert [item.metadata["step_index"] for item in result.captured
            if item.values["mounts"]["mount_0"]["telemetry"]] == [0, 2, 4]


def test_multi_pad_capture_keeps_separate_meshes():
    bearing = ALB.build_bearing(ALB.BearingConfig(multi_pad_spec()), output_capture=OutputCapturePolicy())
    result = bearing.calculate(displacement=(1e-6, 0.), time=0.)
    pads = result.details.values["captured"]["pads"]
    assert len(pads) == 6
    assert "temperature" in pads["pad_2"]["fields"]
    assert "temperature" not in pads["pad_0"]["fields"]


def test_checkpoint_restores_opt_in_actuation_cache():
    bearing = ALB.build_bearing(pid_config(None), output_capture=OutputCapturePolicy())
    first = bearing.calculate(displacement=(1e-6, 0.), time=0.)
    token = bearing._runtime.checkpoint()
    bearing.calculate(displacement=(3e-6, 0.), time=TIME_STEP)
    bearing._runtime.restore(token)
    snapshot = capture_runtime(bearing._runtime, bearing.output_capture.fields)
    for name in ("spool", "control_command"):
        np.testing.assert_array_equal(snapshot.values["telemetry"]["pad"][name],
                                      first.details.values["captured"]["telemetry"]["pad"][name])


def test_cancel_simulation_returns_only_committed_states_and_final_fields():
    simulation = ALB.build_simulation(simulation_config(pid_config(None), steps=5,
        output_capture=OutputCapturePolicy()))
    checks = iter([False, False, True])
    with pytest.raises(OperationCancelled) as error:
        simulation.run(cancellation_requested=lambda: next(checks))
    result = error.value.partial_result
    np.testing.assert_array_equal(result.time, [0., TIME_STEP])
    assert result.metadata["cancelled"]
    assert not result.metadata["complete"]
    assert len(result.captured) == 2
    assert result.captured[-1].values["mounts"]["mount_0"]["pads"]
    with pytest.raises(ALB.SimulationError, match="one-shot"):
        simulation.run()


def test_cancel_before_first_step_publishes_nothing():
    simulation = ALB.build_simulation(simulation_config(liquid_config(), steps=3,
        output_capture=OutputCapturePolicy()))
    with pytest.raises(OperationCancelled) as error:
        simulation.run(cancellation_requested=lambda: True)
    assert error.value.partial_result.time.size == 0
    assert not error.value.partial_result.captured


def test_cancel_orbit_preserves_samples_and_capture_selection():
    bearing = ALB.build_bearing(liquid_config(), output_capture=OutputCapturePolicy())
    checks = iter([False, False, True])
    with pytest.raises(OperationCancelled) as error:
        bearing.analysis.trace_orbit(ALB.EllipseTrajectory((0., 0.), (1e-6, 1e-6)),
            np.arange(5) * TIME_STEP, frequency_hz=50., cancellation_requested=lambda: next(checks))
    partial = error.value.partial_result
    assert partial.values["force"].shape == (2, 2)
    assert partial.values["captured"]["step_00000001"]["pads"]
    with pytest.raises(RuntimeError, match="no bearing result"):
        _ = bearing.latest_result


def test_cancel_equilibrium_is_distinct_from_numerical_failure():
    bearing = ALB.build_bearing(liquid_config())
    with pytest.raises(OperationCancelled) as error:
        bearing.analysis.find_equilibrium((0., -10.), cancellation_requested=lambda: True)
    assert error.value.partial_result.values["evaluation_force"].shape == (0, 2)


def test_cancel_reverse_orbit_preserves_completed_forward_orbit():
    bearing = ALB.build_bearing(liquid_config(time_step=1e-3))
    checks = iter([False] * 9 + [True])
    with pytest.raises(OperationCancelled) as error:
        bearing.analysis.dynamic_coefficients(ALB.EllipseTrajectory((0., 0.), (1e-6, 1e-6)),
            np.arange(8) * 1e-3, frequency_hz=125., cancellation_requested=lambda: next(checks))
    partial = error.value.partial_result
    assert len(partial.values["forward"]["time"]) == 8
    assert len(partial.values["reverse"]["time"]) == 1
    assert "stiffness" not in partial.values


def test_cancel_harmonic_before_base_does_not_solve():
    bearing = ALB.build_bearing(liquid_config())
    with pytest.raises(OperationCancelled):
        bearing.analysis.harmonic_linearize((0., 0.), 50., cancellation_requested=lambda: True)


def test_capture_policy_rejects_invalid_selection():
    with pytest.raises(ValueError):
        OutputCapturePolicy(fields=("made_up",))
    with pytest.raises(ValueError):
        OutputCapturePolicy(field_downsample=True)
    with pytest.raises(ValueError):
        OutputCapturePolicy(telemetry_downsample=0)
