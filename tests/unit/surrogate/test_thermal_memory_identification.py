"""Verify training KC audits retain force signs and coherent sample windows."""

import numpy as np
import pytest

pytest.importorskip("torch")

from ALB.surrogate.training.thermal_memory_training import (
    Trajectory,
    identify_trajectory_kc,
)


@pytest.mark.parametrize("frequency", [5.0, 23.0])
def test_training_kc_discards_transient_and_endpoint_with_bearing_force_sign(
    frequency: float,
) -> None:
    points_per_cycle = 64
    time = np.arange(4 * points_per_cycle + 1) / (points_per_cycle * frequency)
    angle = 2 * np.pi * frequency * time
    stiffness = np.array([[8.0, -2.3], [1.1, 5.0]])
    damping = np.array([[0.2, 0.03], [-0.04, 0.12]])
    records = []
    for direction in (1, -1):
        displacement = np.column_stack(
            (0.3 * np.cos(angle), direction * 0.7 * np.sin(angle))
        )
        velocity = 2 * np.pi * frequency * np.column_stack(
            (-0.3 * np.sin(angle), direction * 0.7 * np.cos(angle))
        )
        force = -(displacement @ stiffness.T + velocity @ damping.T)
        # These samples must not enter the retained whole-cycle FFT.
        force[:points_per_cycle] = 1e6
        force[-1] = -1e6
        inputs = np.zeros((len(time), 12))
        inputs[:, :2] = displacement
        records.append(Trajectory(
            f"orbit_{direction}", "audit", "kc_group", time, inputs, force, {},
        ))
    positive, negative = records
    result = identify_trajectory_kc(
        positive, negative, positive.force, negative.force,
        frequency_hz=frequency, discard_cycles=1, points_per_cycle=points_per_cycle,
    )
    np.testing.assert_allclose(result["k"], stiffness, rtol=1e-13, atol=1e-13)
    np.testing.assert_allclose(result["c"], damping, rtol=1e-13, atol=1e-13)
