"""Check shared frequency identification against independent analytic forces."""

import numpy as np
import pytest

from ALB.core.numerics.identification import recognize_kc


@pytest.mark.parametrize("frequency", [5.0, 23.0])
@pytest.mark.parametrize("window", [None, [0.25, 0.75]])
def test_two_orbits_recover_cross_coupled_stiffness_and_damping(
    frequency: float, window: list[float] | None
) -> None:
    time = np.arange(256) / (64 * frequency)
    angle = 2 * np.pi * frequency * time
    rotation = np.array([[np.cos(0.37), -np.sin(0.37)],
                         [np.sin(0.37), np.cos(0.37)]])
    stiffness = np.array([[8.0, -2.3], [1.1, 5.0]])
    damping = np.array([[0.2, 0.03], [-0.04, 0.12]])
    signals = []
    for direction in (1, -1):
        displacement = rotation @ np.array(
            [0.3 * np.cos(angle), direction * 0.7 * np.sin(angle)]
        )
        velocity = 2 * np.pi * frequency * rotation @ np.array(
            [-0.3 * np.sin(angle), direction * 0.7 * np.cos(angle)]
        )
        force = stiffness @ displacement + damping @ velocity
        signals.extend((displacement, force))
    result = recognize_kc(time, frequency, *signals, tr=window)
    np.testing.assert_allclose(result["k"], stiffness, rtol=1e-13, atol=1e-13)
    np.testing.assert_allclose(result["c"], damping, rtol=1e-13, atol=1e-13)
    np.testing.assert_allclose(
        result["h"], stiffness + 2j * np.pi * frequency * damping,
        rtol=1e-13, atol=1e-13,
    )
