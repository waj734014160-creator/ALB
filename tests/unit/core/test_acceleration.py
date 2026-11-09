"""Shared bounded IQN-ILS and exact dynamics compatibility."""
import numpy as np
import pytest
from ALB.core.numerics.acceleration import IQNILSAccelerator
from ALB.dynamics.predictor_corrector import IQNILSAccelerator as CompatibilityAccelerator


def test_shared_alias_and_clustered_spectrum():
    assert CompatibilityAccelerator is IQNILSAccelerator
    spectrum = np.array([0.3, 0.31, 0.32, 0.33, -3.0, -10.0])
    target = np.arange(1.0, 7.0)
    rhs = (1.0 - spectrum) * target

    def solve(accelerator=None):
        x = np.zeros(6)
        for iteration in range(1, 1001):
            trial = spectrum * x + rhs
            residual = trial - x
            if np.max(np.abs(residual)) < 1e-10:
                return iteration, x
            x = x + 0.1 * residual if accelerator is None else accelerator.update(x, trial, residual)
        raise AssertionError("synthetic fixed point did not converge")

    picard, xp = solve()
    anderson, xa = solve(IQNILSAccelerator(0.1, max_columns=6))
    assert anderson < picard / 10
    np.testing.assert_allclose(xa, target, rtol=0, atol=2e-10)
    np.testing.assert_allclose(xp, target, rtol=0, atol=2e-10)


@pytest.mark.parametrize("invalid", [0, -1, True, 2.5])
def test_column_depth_is_a_positive_integer(invalid):
    with pytest.raises((ValueError, TypeError)):
        IQNILSAccelerator(0.5, max_columns=invalid)


def test_bounded_history_uses_the_newest_columns():
    rng = np.random.default_rng(37)
    accelerator = IQNILSAccelerator(0.5, reuse_steps=2, max_columns=3)
    for _ in range(2):
        accelerator.begin_step()
        for _ in range(7):
            x, y, r = rng.normal(size=(3, 8))
            accelerator.update(x, y, r)
        v, w = accelerator._current_columns()
        assert len(v) == len(w) == 3
        np.testing.assert_array_equal(v[0], accelerator._residuals[-1] - accelerator._residuals[-2])
        accelerator.end_step()
    assert len(accelerator._history) == 2
