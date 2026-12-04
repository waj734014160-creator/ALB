"""Public API acceptance for grouped bearing forces and independent PC rows."""
from types import SimpleNamespace

import numpy as np
import pytest

import ALB
from ALB.dynamics import PredictorCorrectorOptions
from ALB.dynamics.rotor import RossRotor
from ALB.physics.bearing.units import BearingScaleSet, BearingUnitAdapter
from tests._support.dynamics.analytic_bearings import LinearSpoolProvider
from tools.reference.generate_surrogate_c4_builder_reference_v1 import (
    SYNTHETIC_PARAMETERS, build_synthetic_package,
)
from pathlib import Path


class TwoNodePlant:
    ndof = 8
    number_dof = 4

    def _lti(self, speed):
        eye = np.eye(8)
        zeros = np.zeros_like(eye)
        return SimpleNamespace(A=np.block([[zeros, eye], [-2e4 * eye, -20 * eye]]),
                               B=np.vstack([zeros, eye]), C=np.eye(16), D=np.zeros((16, 8)))


@pytest.fixture(scope="module")
def package(tmp_path_factory):
    root = tmp_path_factory.mktemp("batch_surrogate")
    with np.load(Path(__file__).resolve().parents[3] / "refs/surrogate_c4_builder_reference_v1.npz") as data:
        return build_synthetic_package(root / "film", data, "synthetic_full_fit_frame")


def case(package, freq=50., dt=1e-4, *, steps=3, **options):
    rotor = RossRotor(TwoNodePlant(), speed=2*np.pi*freq, dt=dt)
    mounts = []
    for node, unit in enumerate(("dimensional", "nondimensional")):
        c = (node+1)*1e-4
        params = dict(SYNTHETIC_PARAMETERS, c=c, freq=freq+node, ps=3000.*(1+node))
        provider = LinearSpoolProvider(2000.) if node == 0 else None
        scales = BearingScaleSet("dimensional", unit, c, 1/(2*np.pi*params["freq"]), c*2*np.pi*params["freq"],
                                 params["ps"]*params["l"]*params["r"]/2, 1.,
                                 "test", "test", "test", "test", "test")
        config = ALB.BearingConfig({
            "family": "surrogate", "unit_system": unit, "time_step": dt/scales.St if node else dt, "node": node,
            "model_package": {"path": package.name, "symmetry": "c4", "c4_blend_ratio": .1},
            "runtime": {"spool_mode": "external" if provider else "fixed",
                        **({} if provider else {"spool": [.2, -.1]}), "parameters": params},
        }, resource_root=package.parent)
        mounts.append(ALB.BearingMount(config, node, unit_adapter=BearingUnitAdapter(scales) if node else None,
                                       spool_provider=provider))
    return ALB.SimulationConfig(rotor, tuple(mounts), dt, steps,
        initial_rotor_state=np.array([2e-5, 1e-6, 0., 0., -4e-5, 2e-6] + [0.]*10),
        integrator="predictor_corrector", predictor_corrector=PredictorCorrectorOptions(**options),
        loads=({"type": "static", "force": [2., 3.], "node": 1},))


def test_two_ends(package, monkeypatch):
    from ALB.surrogate.networks import Net
    reference = ALB.build_simulation(case(package)).run()
    from ALB.surrogate.runtime import SurrogateBearingRuntime
    from collections import Counter
    commits = Counter()
    publish = SurrogateBearingRuntime.commit_force
    def count_publish(runtime, force):
        commits[runtime.node_link] += 1
        return publish(runtime, force)
    monkeypatch.setattr(SurrogateBearingRuntime, "commit_force", count_publish)
    sizes = []
    forward = Net.forward
    def observed(net, inputs):
        sizes.append(len(inputs))
        return forward(net, inputs)
    monkeypatch.setattr(Net, "forward", observed)
    config = case(package)
    result = ALB.build_simulation(config).run(batch_forces=True)
    stats = result.metadata["predictor_corrector_diagnostics"]
    assert commits == {0: 4, 1: 4}
    assert stats["commits"] == 4 and stats["commit_evaluations"] == 8
    assert len(config.mounts[0].spool_provider.samples) == 4
    assert len(sizes) == stats["trial_iterations"] + stats["commits"] and min(sizes) >= 2
    np.testing.assert_allclose(result.bearing_force, reference.bearing_force, rtol=2e-6, atol=1e-6)
    np.testing.assert_allclose(result.rotor_displacement, reference.rotor_displacement, atol=1e-12)


def test_independent_rows_keep_order_and_partial_history(package, monkeypatch):
    slow = case(package, freq=75., dt=8e-5, steps=4)
    failed = case(package, freq=55., dt=7e-5, max_iterations=1, atol=1e-16,
                  rtol=0., on_nonconvergence="raise")
    quick = case(package, freq=40., dt=5e-5, steps=2, mode="pece")
    scalar_slow = ALB.build_simulation(case(package, freq=75., dt=8e-5, steps=4)).run()
    scalar_quick = ALB.build_simulation(case(package, freq=40., dt=5e-5, steps=2, mode="pece")).run()
    from ALB.surrogate.networks import Net
    sizes = []
    forward = Net.forward
    def observed(net, inputs):
        sizes.append(len(inputs))
        return forward(net, inputs)
    monkeypatch.setattr(Net, "forward", observed)
    results = ALB.run_simulation_batch([slow, failed, quick], batch_size=3)
    assert max(sizes) > 4
    error = results[1]
    assert isinstance(error, ALB.SimulationError) and "did not converge" in str(error.__cause__)
    assert error.partial_result.time.tolist() == [0.]
    assert error.partial_result.metadata["committed_steps"] == 1
    assert failed.mounts[0].spool_provider.samples == [0.]
    for result, config, original in ((results[0], slow, scalar_slow), (results[2], quick, scalar_quick)):
        np.testing.assert_array_equal(result.time, original.time)
        np.testing.assert_allclose(result.bearing_force, original.bearing_force, rtol=2e-6, atol=1e-6)
        np.testing.assert_allclose(result.rotor_displacement, original.rotor_displacement, atol=1e-12)
        stats = result.metadata["predictor_corrector_diagnostics"]
        assert stats["commit_evaluations"] == 2*(config.steps+1)
        assert len(config.mounts[0].spool_provider.samples) == config.steps+1
    assert results[0].metadata["predictor_corrector_diagnostics"]["iterations_per_step"]["max"] > 1
    assert results[2].metadata["predictor_corrector_diagnostics"]["iterations_per_step"]["max"] == 1


def test_range_failure_after_a_successful_step(package, monkeypatch):
    bad = case(package)
    healthy = case(package)
    propagate = bad.rotor._propagate_trial
    def bounded(*args):
        if bad.mounts[0].spool_provider.samples[-1] >= bad.time_step:
            raise ValueError("eccentricity outside validated range")
        return propagate(*args)
    monkeypatch.setattr(bad.rotor, "_propagate_trial", bounded)
    error, ok = ALB.run_simulation_batch([bad, healthy])
    assert isinstance(error, ALB.SimulationError) and "eccentricity" in str(error.__cause__)
    assert error.partial_result.time.tolist() == [0., bad.time_step]
    assert np.isfinite(error.partial_result.bearing_force).all()
    assert ok.metadata["complete"] and len(ok.time) == 4


def test_stateful_fallback_sampling_and_thermal_history():
    from tests._support.simulation_0_4_6 import TIME_STEP, pid_config, simulation_config
    from tools.reference.generate_coupling_staggered_pre_0_4_7_reference import thermal_liquid_spec
    for bearing in (pid_config(2*TIME_STEP), ALB.BearingConfig(thermal_liquid_spec(True))):
        def build():
            return ALB.build_simulation(simulation_config(bearing, steps=4, integrator="predictor_corrector"))
        scalar, grouped = build(), build()
        first = scalar.run()
        second = grouped.run(batch_forces=True)
        np.testing.assert_array_equal(first.bearing_force, second.bearing_force)
        np.testing.assert_array_equal(first.rotor_displacement, second.rotor_displacement)
        left, right = scalar._coupling.bearings[0], grouped._coupling.bearings[0]
        if hasattr(left, "_controller"):
            assert left._control_counter == right._control_counter == 5
            assert len(left._controller.results) == len(right._controller.results) == 3
        else:
            np.testing.assert_array_equal(left._temperature_prev, right._temperature_prev)


@pytest.mark.parametrize("bad", [0, -1, True, 2.5])
def test_invalid_capacity(bad):
    with pytest.raises(ValueError, match="positive integer"):
        ALB.run_simulation_batch([], batch_size=bad)


def test_weights_scalers_precision_and_seam_partition(package, tmp_path, monkeypatch):
    import hashlib
    import json
    import shutil
    import torch
    from ALB.api.building import build_runtime
    from ALB.contracts import BearingInput
    from ALB.surrogate.networks import Net
    from ALB.surrogate.runtime import SurrogateBearingRuntime
    from ALB.surrogate.scaler_io import load_scaler, write_scaler

    def variant(role, name):
        folder = tmp_path / name
        shutil.copytree(package, folder)
        manifest = json.loads((folder / "manifest.json").read_text())
        artifact = manifest["artifacts"][role]
        path = folder / artifact["path"]
        if role == "model":
            checkpoint = torch.load(path, weights_only=True)
            checkpoint["model_state_dict"]["layers.0.bias"] += 1.
            torch.save(checkpoint, path)
        else:
            scaler = load_scaler(path)
            scaler.data_min_ += .5
            write_scaler(scaler, path)
        artifact["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        (folder / "manifest.json").write_text(json.dumps(manifest))
        return folder

    changed_net = variant("model", "changed_net")
    changed_scaler = variant("input_scaler", "changed_scaler")
    ports = []
    for i, (folder, width) in enumerate([
        (package, .1), (changed_net, .1), (package, .1), (changed_scaler, .1),
        (package, .2), (package, .1),
    ]):
        cfg = ALB.BearingConfig({
            "family": "surrogate", "unit_system": "nondimensional", "time_step": .1, "node": 0,
            "model_package": {"path": folder.name, "symmetry": "c4", "c4_blend_ratio": width},
            "runtime": {"parameters": SYNTHETIC_PARAMETERS},
        }, resource_root=folder.parent)
        runtime = build_runtime(cfg)
        if i == 5:
            runtime._model.model.double()
        ports.append((runtime, BearingInput([.3+.01*i, .01], [.04, -.1], 0., "nondimensional")))
    reference = np.array([r.probe_force(dto) for r, dto in ports])
    sizes = []
    forward = Net.forward
    def observe(net, inputs):
        sizes.append((len(inputs), inputs.dtype))
        return forward(net, inputs)
    monkeypatch.setattr(Net, "forward", observe)
    result = SurrogateBearingRuntime.probe_force_batch(ports)
    np.testing.assert_allclose(result, reference, rtol=2e-6, atol=1e-6)
    assert len(sizes) == 5
    assert sorted(n for n, _ in sizes) == [2, 2, 2, 2, 4]
    assert sum(dtype is torch.float64 for _, dtype in sizes) == 1
    assert SurrogateBearingRuntime.probe_force_batch([]).shape == (0, 2)
