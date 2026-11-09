"""Fixed PID reference, coordinate units, and legacy zero-reference behavior."""

from __future__ import annotations

import numpy as np
import pytest

import ALB
from ALB.api.building import build_runtime
from ALB.config import PIDConfig
from ALB.contracts import BearingInput
from ALB.control.pid import PID
from tests._support.simulation_0_4_6 import pid_spec


def _controller(reference=(0.0, 0.0), **overrides):
    values = dict(dt=0.001, kp=0.3, ki=0.0, kd=0.3, freq=50.0,
                  reference_position=np.asarray(reference))
    values.update(overrides)
    return PID(PIDConfig(**values))


def _run(controller, positions):
    outputs = []
    for index, position in enumerate(positions):
        controller.input(index * controller.sample_period, position)
        outputs.append(controller.evaluate())
    return np.asarray(outputs)


def test_static_at_reference_has_zero_command_after_reset():
    reference = np.array([0.25, -0.4])
    controller = _controller(reference)
    np.testing.assert_array_equal(_run(controller, [reference] * 3), np.zeros((3, 2)))
    _run(controller, [reference + [0.1, 0.0]])
    controller._reset_for_owner()
    np.testing.assert_array_equal(_run(controller, [reference] * 3), np.zeros((3, 2)))
    assert np.linalg.norm(_run(_controller(), [reference])[0]) > 0.0


def test_translation_preserves_pid_terms_including_sampling_period():
    reference = np.array([0.25, -0.4])
    offsets = np.array([[0., 0.], [.01, -.02], [-.02, .01], [.03, .04]])
    translated = _controller(reference, ki=0.05, control_period=0.004)
    centered = _controller(ki=0.05, control_period=0.004)
    np.testing.assert_allclose(_run(translated, reference + offsets),
                               _run(centered, offsets), rtol=1e-13, atol=1e-15)
    for field in ("error", "delta_error", "kp_calc", "ki_calc", "kd_calc"):
        np.testing.assert_allclose(np.stack(translated.results[field]),
                                   np.stack(centered.results[field]), atol=1e-15)
    np.testing.assert_array_equal(translated.results.iloc[0]["input"], reference)


def test_zero_kp_and_ki_make_fixed_references_equivalent():
    positions = np.array([[.25, -.4], [.26, -.42], [.23, -.39]])
    np.testing.assert_allclose(_run(_controller(kp=0.), positions),
                               _run(_controller([.25, -.4], kp=0.), positions),
                               atol=1e-15)


def test_reference_is_subtracted_before_sensor_projection_and_clipping():
    controller = _controller([0.7, 0.7], kd=0.)
    output = _run(controller, [[0.8, 0.8]])[0]
    np.testing.assert_allclose(output, [0.3 * np.sqrt(2) * 0.1, 0.], atol=1e-15)


def test_config_and_runtime_copy_reference():
    reference = np.array([0.25, -0.4])
    config = PIDConfig(reference_position=reference)
    controller = PID(config)
    reference[:] = 0.
    config.reference_position[:] = 0.
    np.testing.assert_array_equal(controller.reference_position, [0.25, -0.4])


@pytest.mark.parametrize("reference", [None, 0., [0.], [0., 0., 0.], [[0., 0.]],
                                       [np.nan, 0.], [0., np.inf], [1j, 0.],
                                       [True, 0.], ["0", 0.]])
def test_invalid_reference_rejected_at_native_and_public_boundaries(reference):
    with pytest.raises((ValueError, TypeError), match="reference_position"):
        PIDConfig(reference_position=reference)
    spec = pid_spec(None)
    spec["control"]["reference_position"] = reference
    with pytest.raises(ALB.ConfigurationError, match="reference_position"):
        ALB.BearingConfig(spec)


@pytest.mark.parametrize("mode", ["fuzzy_pid", "uncontrolled", "external_spool"])
def test_reference_rejected_for_other_control_modes(mode):
    spec = pid_spec(None)
    spec["control"] = {"mode": mode, "reference_position": [0., 0.]}
    with pytest.raises(ALB.ConfigurationError, match="reference_position"):
        ALB.BearingConfig(spec)


def test_public_build_uses_clearance_normalized_reference():
    spec = pid_spec(None)
    spec["film"]["clearance"] = 0.00012
    spec["control"]["reference_position"] = [0.25, -0.4]
    config = ALB.BearingConfig(spec)
    restored = ALB.BearingConfig(config.to_dict()["spec"])
    runtime = build_runtime(restored)
    runtime._reset_for_owner()
    command = runtime.sample_actuator_command(BearingInput(
        time=0., displacement=np.array([0.25, -0.4]) * .00012,
        velocity=np.zeros(2), unit_system="dimensional",
    ))
    np.testing.assert_allclose(command, np.zeros(2), atol=1e-15)
