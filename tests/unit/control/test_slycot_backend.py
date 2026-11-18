"""ALB pins python-control to Slycot for realizations and LQG synthesis.

Without the pin, python-control silently switches to SciPy when Slycot is not
installed. ``scipy.signal.tf2ss`` returns the unscaled controllable canonical
form, while SLICOT TD04AD balances the states with powers of ten, so the same
code produced valve states that differed by ``diag(-1, -1000)`` and an LQG
design with unit valve-state weights that saturated on one machine only.
"""

import control
import numpy as np
import pytest

import ALB.control.lqg as lqg_module
import ALB.control.state_space as state_space
import ALB.control.valve as valve_module
from ALB.control.valve import MOOG_2ND_TW, MOOG_2ND_ZETA, moog_2nd_servovalve
from tools.manual.control.LQG.simple_rotor_lqg_vibration import (
    SimpleRotorCaseConfig,
    _build_controller,
)


def test_second_order_valve_uses_the_slicot_td04ad_realization():
    """The valve states are the balanced TD04AD states on every machine."""

    model = moog_2nd_servovalve(dt=1.0e-3).main_model
    scaled_stiffness = 1.0 / MOOG_2ND_TW**2 / 1000.0
    damping = 2.0 * MOOG_2ND_ZETA / MOOG_2ND_TW

    # scipy.signal.tf2ss would give [[-damping, -1000*scaled_stiffness], [1, 0]].
    np.testing.assert_allclose(
        model.A, [[-damping, -scaled_stiffness], [1000.0, 0.0]], rtol=1e-12, atol=1e-12
    )
    np.testing.assert_allclose(model.B, [[-1.0], [0.0]], rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(
        model.C, [[0.0, -scaled_stiffness]], rtol=1e-12, atol=1e-12
    )
    np.testing.assert_array_equal(model.D, [[0.0]])


def test_transfer_function_conversion_refuses_the_scipy_fallback(monkeypatch):
    """A missing Slycot backend is an error, not a silent change of states."""

    monkeypatch.setattr(state_space, "slycot_check", lambda: False)
    with pytest.raises(ImportError, match="Slycot backend"):
        moog_2nd_servovalve(dt=1.0e-3)


def test_lqg_synthesis_pins_the_slycot_riccati_backend(monkeypatch):
    """Both Riccati solves of the standard branch request Slycot explicitly."""

    calls = []
    original_lqr = lqg_module.lqr
    original_lqe = lqg_module.lqe

    def recording_lqr(*args, **kwargs):
        calls.append(("lqr", kwargs.get("method")))
        return original_lqr(*args, **kwargs)

    def recording_lqe(*args, **kwargs):
        calls.append(("lqe", kwargs.get("method")))
        return original_lqe(*args, **kwargs)

    monkeypatch.setattr(lqg_module, "lqr", recording_lqr)
    monkeypatch.setattr(lqg_module, "lqe", recording_lqe)
    _build_controller(SimpleRotorCaseConfig())

    assert calls == [("lqr", "slycot"), ("lqe", "slycot")]


def test_lqg_synthesis_refuses_the_scipy_fallback(monkeypatch):
    """LQG synthesis fails loudly when Slycot is unavailable."""

    # Stub the valve conversion so the synthesis guard itself is reached.
    monkeypatch.setattr(
        valve_module,
        "_tf2ss",
        lambda system: control.tf2ss(system, method="scipy"),
    )
    monkeypatch.setattr(state_space, "slycot_check", lambda: False)
    with pytest.raises(ImportError, match="LQG controller synthesis"):
        _build_controller(SimpleRotorCaseConfig())
