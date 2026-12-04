"""Materialize strict 0.4 configurations into native bearing runtimes."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np

from ALB.config.control_models import (
    FuzzyPIDConfig,
    PIDConfig,
    SecondOrderServoConfig,
    StaticServoConfig,
    TransferFunctionServoConfig,
)
from ALB.config.film_models import FPBConfig, HydConfig, NodimPadConfig
from ALB.config.gas_models import GasConfig
from ALB.config.hydraulics_models import (
    HybridOrificeConfig,
    NodimOrificeConfig,
    OrificeConfig,
    TankConfig,
)
from ALB.config.system_models import ALBConfig, NodimALBConfig
from ALB.config.thermal_models import ThermalConfig
from ALB.core.time import control_steps_per_period
from ALB.physics.bearing.solver import MultiPad, _build_liquid_film_runtime
from ALB.physics.gas.runtime import GasFilmRuntime
from ALB.physics.thermal.solver import (
    NodimThermalHydroBearing,
    ThermalHydroBearing,
)
from ALB.systems.alb.assembly_runtime import assemble_active_runtime
from ALB.surrogate.package import load_albnn_package
from ALB.surrogate.runtime import SurrogateBearingRuntime

from .config import BearingConfig, load_bearing_config
from ._config_fields import (
    DIMENSIONAL_FILM_FIELDS,
    GAS_FILM_FIELDS,
    NONDIMENSIONAL_FILM_FIELDS,
    native_name_map,
)
from .errors import BuildError, ConfigurationError


_DIMENSIONAL_FILM_MAP = native_name_map(DIMENSIONAL_FILM_FIELDS)
_NONDIMENSIONAL_FILM_MAP = native_name_map(NONDIMENSIONAL_FILM_FIELDS)
_GAS_FILM_MAP = native_name_map(GAS_FILM_FIELDS)


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    if isinstance(value, np.ndarray):
        return value.copy()
    return value


def _translate(
    source: Mapping[str, Any],
    names: Mapping[str, str],
) -> dict[str, Any]:
    return {
        names[key]: _plain(value)
        for key, value in source.items()
        if key in names
    }


def _thermal_config(
    config: BearingConfig,
) -> ThermalConfig | None:
    thermal = config.spec.get("thermal")
    if thermal is None:
        return None
    assert isinstance(thermal, Mapping)
    values = _plain(thermal)
    values["args_nodim"] = config.unit_system == "nondimensional"
    values["dt"] = float(config.spec["time_step"])
    resolved = ThermalConfig(**values)
    if (
        resolved.dt is None
        or float(resolved.dt) != float(config.spec["time_step"])
    ):
        raise ValueError(
            "thermal.dt must equal bearing time_step after materialization"
        )
    return resolved


def _dimensional_pad(config: BearingConfig, *, active: bool) -> HydConfig:
    film = config.spec["film"]
    assert isinstance(film, Mapping)
    values = _translate(film, _DIMENSIONAL_FILM_MAP)
    values["node_link"] = config.spec.get("node")
    if active:
        values["thermal_config"] = _thermal_config(config)
        return FPBConfig(**values)
    return HydConfig(**values)


def _nondimensional_pad(config: BearingConfig) -> NodimPadConfig:
    film = config.spec["film"]
    assert isinstance(film, Mapping)
    values = _translate(film, _NONDIMENSIONAL_FILM_MAP)
    values["node_link"] = config.spec.get("node")
    values["thermal_config"] = _thermal_config(config)
    return NodimPadConfig(**values)


def _liquid_restrictors(
    config: BearingConfig,
) -> HybridOrificeConfig | None:
    source = config.spec.get("restrictors")
    if source is None:
        return None
    assert isinstance(source, Mapping)
    return HybridOrificeConfig(
        positions=_plain(source["positions"]),
        radius=source.get("radius"),
        cq=source.get("flow_coefficient"),
        pressure=source.get("pressure"),
        discharge_coefficient=float(
            source.get("discharge_coefficient", 0.6)
        ),
    )


def _active_config(
    config: BearingConfig,
    *,
    check_control_period: bool = True,
) -> ALBConfig | NodimALBConfig:
    nodim = config.unit_system == "nondimensional"
    pad = (
        _nondimensional_pad(config)
        if nodim
        else _dimensional_pad(config, active=True)
    )
    restrictors = config.spec["restrictors"]
    assert isinstance(restrictors, Mapping)
    positions = _plain(restrictors.get("positions", []))
    orifice: NodimOrificeConfig | OrificeConfig
    if nodim:
        orifice = NodimOrificeConfig(
            position=np.asarray(positions, dtype=float),
            cq0=float(restrictors.get("base_flow_coefficient", 1.0)),
            cq1=float(
                restrictors.get(
                    "spool_flow_coefficient",
                    restrictors.get("flow_coefficient", 1.0),
                )
            ),
            cq2=float(
                restrictors.get("pressure_flow_coefficient", 0.0)
            ),
            ps=float(restrictors.get("supply_pressure", 1.0)),
            p0=float(restrictors.get("tank_pressure", 0.0)),
            flow_projection=str(
                restrictors.get("flow_projection", "nearest_node")
            ),
        )
    else:
        orifice = OrificeConfig(
            position=positions,
            ps=float(
                restrictors.get(
                    "supply_pressure",
                    getattr(pad, "ps", 7.0e6),
                )
            ),
            p0=float(restrictors.get("tank_pressure", 0.0)),
            cq1_nondim=restrictors.get("flow_coefficient"),
            diameter=float(restrictors.get("orifice_diameter", 0.002)),
            length=float(restrictors.get("orifice_length", 0.02)),
            valve_area=float(
                restrictors.get("valve_area", 1.83e-5 / 15)
            ),
            discharge_coefficient=float(
                restrictors.get("discharge_coefficient", 0.6)
            ),
            flow_projection=str(
                restrictors.get("flow_projection", "nearest_node")
            ),
        )

    tank_source = config.spec["tank"]
    assert isinstance(tank_source, Mapping)
    tank = TankConfig(
        xrange=_plain(tank_source.get("x_range", [0.49, 0.51])),
        zrange=_plain(tank_source.get("z_range", [0.2, 0.8])),
        h_tank=float(tank_source.get("depth_ratio", 2.0)),
    )
    valve_source = config.spec["valve"]
    assert isinstance(valve_source, Mapping)
    valve_model = str(valve_source["model"])
    valve: (
        SecondOrderServoConfig
        | StaticServoConfig
        | TransferFunctionServoConfig
    )
    if valve_model == "second_order":
        valve = SecondOrderServoConfig(
            dt=float(config.spec["time_step"]),
            natural_frequency_hz=float(
                valve_source["natural_frequency_hz"]
            ),
            damping_ratio=float(valve_source["damping_ratio"]),
            delay=float(valve_source.get("delay", 0.0)),
        )
    elif valve_model == "transfer_function":
        valve = TransferFunctionServoConfig(
            dt=float(config.spec["time_step"]),
            numerator=tuple(
                float(value) for value in valve_source["numerator"]
            ),
            denominator=tuple(
                float(value) for value in valve_source["denominator"]
            ),
        )
    else:
        valve = StaticServoConfig(dt=float(config.spec["time_step"]))
    control_source = config.spec["control"]
    assert isinstance(control_source, Mapping)
    mode = str(control_source["mode"])
    controller: PIDConfig | FuzzyPIDConfig | None
    if mode == "pid":
        gains = control_source["gains"]
        assert isinstance(gains, Mapping)
        controller = PIDConfig(
            dt=float(config.spec["time_step"]),
            kp=float(gains.get("kp", 0.0)),
            ki=float(gains.get("ki", 0.0)),
            kd=float(gains.get("kd", 0.0)),
            uf=float(gains.get("feedforward", 0.0)),
            freq=float(control_source.get("frequency_hz", 50.0)),
            sensor_angles=np.asarray(
                control_source.get("sensor_angles_deg", [45.0, 135.0]),
                dtype=float,
            ),
            control_period=_control_period(control_source),
            reference_position=np.asarray(
                control_source.get("reference_position", [0.0, 0.0]),
                dtype=float,
            ),
        )
    elif mode == "fuzzy_pid":
        rule_path = str(control_source.get("rule_path", "fuzzy_rules.csv"))
        if config.resource_root is not None:
            rule_path = str((config.resource_root / rule_path).resolve())
        controller = FuzzyPIDConfig(
            dt=float(config.spec["time_step"]),
            freq=float(control_source.get("frequency_hz", 5.0)),
            error_range=_plain(
                control_source.get("error_range", [-1.0, 1.0, 0.01])
            ),
            delta_error_range=_plain(
                control_source.get(
                    "delta_error_range",
                    [-1.0, 1.0, 0.01],
                )
            ),
            kp_range=_plain(
                control_source.get("kp_range", [0.0, 1.0, 0.01])
            ),
            ki_range=_plain(
                control_source.get("ki_range", [0.0, 0.0, 0.01])
            ),
            kd_range=_plain(
                control_source.get("kd_range", [0.0, 1.0, 0.01])
            ),
            rule_path=rule_path,
            sensor_angles=_plain(
                control_source.get("sensor_angles_deg", [45.0, 135.0])
            ),
            control_period=_control_period(control_source),
        )
    else:
        controller = None

    transforms = config.spec.get("transforms", {})
    assert isinstance(transforms, Mapping)
    common: dict[str, Any] = {
        "pad_config": pad,
        "servo_config": valve,
        "orifice_config": orifice,
        "tank_config": tank,
        "controller_config": controller,
        "dt": float(config.spec["time_step"]),
        "node_link": config.spec.get("node"),
        "gxy": np.asarray(
            transforms.get("displacement_to_control", np.eye(2)),
            dtype=float,
        ),
        "gxyt": np.asarray(
            transforms.get("velocity_to_control", np.zeros((2, 2))),
            dtype=float,
        ),
        "control_mode": mode,
    }
    resolved = NodimALBConfig(**common) if nodim else ALBConfig(**common)
    expected_dt = float(config.spec["time_step"])
    materialized_steps: dict[str, float | None] = {
        "active.dt": resolved.dt,
        "active.valve.dt": resolved.servo_config.dt,
    }
    if resolved.controller_config is not None:
        materialized_steps["active.controller.dt"] = (
            resolved.controller_config.dt
        )
    if resolved.thermal_config is not None:
        materialized_steps["active.thermal.dt"] = resolved.thermal_config.dt
    for path, value in materialized_steps.items():
        if value is None or float(value) != expected_dt:
            raise ValueError(
                f"{path} must equal bearing time_step {expected_dt!r}; "
                f"got {value!r}"
            )
    controller_config = resolved.controller_config
    if (
        check_control_period
        and controller_config is not None
        and controller_config.control_period is not None
        and control_steps_per_period(
            controller_config.control_period,
            expected_dt,
        )
        is None
    ):
        raise ValueError(
            "active.controller.control_period must be an integer multiple "
            f"of bearing time_step {expected_dt!r}; got "
            f"{controller_config.control_period!r}"
        )
    return resolved


def _control_period(control: Mapping[str, Any]) -> float | None:
    """Return the optional controller sampling period of one control section."""

    value = control.get("control_period")
    return None if value is None else float(value)


def _validate_runtime_time_steps(
    config: BearingConfig,
    expected: float,
    *,
    path: str,
    active_paths: frozenset[Path] = frozenset(),
    check_control_period: bool = True,
) -> None:
    """Validate one bearing-local step across every materialized child.

    ``check_control_period=False`` checks only the shared-step rule (ADR-0007
    rule 8). Simulations use it on the requested configuration before a
    controller period forces a step adjustment, so a mismatched bearing
    ``time_step`` is still reported instead of being silently retimed.
    """

    actual = float(config.spec["time_step"])
    if actual != expected:
        raise ConfigurationError(
            f"{path}.time_step must equal bearing-local time_step "
            f"{expected!r}; got {actual!r}"
        )
    try:
        if config.family == "active_lubricated":
            _active_config(config, check_control_period=check_control_period)
        elif (
            config.family == "liquid_film"
            and config.spec.get("thermal") is not None
        ):
            _thermal_config(config)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(
            f"{path} has inconsistent materialized time steps: {exc}"
        ) from exc
    if config.family != "multi_pad":
        return

    pads = config.spec["pads"]
    assert isinstance(pads, tuple)
    for index, item in enumerate(pads):
        child_path = f"{path}.pads[{index}]"
        if isinstance(item, str):
            if config.resource_root is None:
                raise ConfigurationError(
                    f"{child_path} requires a source document resource root"
                )
            source = (config.resource_root / item).resolve()
            if source in active_paths:
                raise ConfigurationError(
                    f"{child_path} creates a recursive multi_pad reference"
                )
            child = load_bearing_config(source)
            child_active_paths = active_paths | {source}
        elif isinstance(item, Mapping):
            child_spec = _plain(item)
            child_spec.setdefault("time_step", actual)
            child_spec.setdefault("node", config.spec.get("node"))
            child_spec.setdefault("unit_system", config.unit_system)
            child = BearingConfig(
                child_spec,
                resource_root=config.resource_root,
            )
            child_active_paths = active_paths
        else:
            raise ConfigurationError(f"{child_path} is not a bearing config")
        _validate_runtime_time_steps(
            child,
            expected,
            path=child_path,
            active_paths=child_active_paths,
            check_control_period=check_control_period,
        )


def _multi_pad_children(
    config: BearingConfig,
    path: str,
) -> list[tuple[str, BearingConfig, bool]]:
    """Return ``(path, config, is_file_reference)`` for each multi-pad child.

    Inline children inherit ``time_step``, ``node``, and ``unit_system`` from
    the parent exactly as runtime materialization does.
    """

    pads = config.spec["pads"]
    assert isinstance(pads, tuple)
    children: list[tuple[str, BearingConfig, bool]] = []
    for index, item in enumerate(pads):
        child_path = f"{path}.pads[{index}]"
        if isinstance(item, str):
            if config.resource_root is None:
                raise ConfigurationError(
                    f"{child_path} requires a source document resource root"
                )
            child = load_bearing_config((config.resource_root / item).resolve())
            children.append((child_path, child, True))
        elif isinstance(item, Mapping):
            child_spec = _plain(item)
            child_spec.setdefault("time_step", config.spec["time_step"])
            child_spec.setdefault("node", config.spec.get("node"))
            child_spec.setdefault("unit_system", config.unit_system)
            child = BearingConfig(child_spec, resource_root=config.resource_root)
            children.append((child_path, child, False))
        else:
            raise ConfigurationError(f"{child_path} is not a bearing config")
    return children


def _control_period_declarations(
    config: BearingConfig,
    path: str,
) -> list[tuple[str, float]]:
    """Return every configured controller sampling period in one tree.

    Values are expressed in the bearing-local time unit of ``time_step``.
    """

    if config.family == "active_lubricated":
        control = config.spec["control"]
        assert isinstance(control, Mapping)
        period = control.get("control_period")
        if period is not None and control.get("mode") in {"pid", "fuzzy_pid"}:
            return [(f"{path}.control.control_period", float(period))]
        return []
    if config.family != "multi_pad":
        return []
    declarations: list[tuple[str, float]] = []
    for child_path, child, _ in _multi_pad_children(config, path):
        declarations.extend(_control_period_declarations(child, child_path))
    return declarations


def _retime_spec(
    spec: dict[str, Any],
    time_step: float,
    path: str,
) -> dict[str, Any]:
    """Replace ``time_step`` in one thawed spec and its inline children."""

    spec["time_step"] = time_step
    if spec.get("family") != "multi_pad":
        return spec
    pads = spec.get("pads", [])
    for index, item in enumerate(pads):
        child_path = f"{path}.pads[{index}]"
        if isinstance(item, str):
            raise ConfigurationError(
                f"{child_path} is a file-referenced pad whose time_step cannot "
                "be adjusted automatically; choose a simulation time_step "
                "that divides control_period exactly"
            )
        if isinstance(item, dict):
            declared = "time_step" in item
            if item.get("family") == "multi_pad":
                _retime_spec(item, time_step, child_path)
                if not declared:
                    # Keep inheriting the parent step as before.
                    del item["time_step"]
            elif declared:
                item["time_step"] = time_step
    return spec


def _retime_bearing_config(
    config: BearingConfig,
    time_step: float,
    *,
    path: str,
) -> BearingConfig:
    """Return a revalidated copy using another bearing-local ``time_step``.

    Inline multi-pad children that declare their own ``time_step`` are
    updated as well; children that inherit it keep inheriting. Controller
    ``control_period`` values are kept because they describe the real
    controller.
    """

    document = config.to_dict()
    spec = _retime_spec(document["spec"], float(time_step), path)
    return BearingConfig(
        spec,
        source_path=config.source_path,
        resource_root=config.resource_root,
    )


def _ros2_support_issue(config: BearingConfig, path: str) -> str | None:
    """Return why a bearing tree cannot use the ROS2 integrator, if any.

    ROS2 evaluates bearing forces at intermediate stage states, so each force
    must be a side-effect-free function of displacement, velocity, spool
    opening, and time. Thermal models keep temperature or viscosity state
    between evaluations (inertia and the transient energy equation) and are
    therefore rejected in the first ROS2 release.
    """

    family = config.family
    if family in {"liquid_film", "active_lubricated"}:
        if config.spec.get("thermal") is not None:
            return (
                f"{path} uses a thermal model whose temperature/viscosity "
                "state is not a side-effect-free function of the rotor state"
            )
        return None
    if family in {"gas_film", "surrogate"}:
        return None
    if family == "multi_pad":
        for child_path, child, _ in _multi_pad_children(config, path):
            if child.family == "active_lubricated":
                return (
                    f"{child_path} is an active bearing inside multi_pad; its "
                    "controller and valve states cannot be integrated there"
                )
            if child.control_mode == "external_spool":
                return (
                    f"{child_path} needs an external spool inside multi_pad, "
                    "which has no spool provider"
                )
            issue = _ros2_support_issue(child, child_path)
            if issue is not None:
                return issue
        return None
    return f"{path} family {family!r} is not supported by the ros2 integrator"


def _predictor_corrector_support_issue(
    config: BearingConfig,
    path: str,
) -> str | None:
    """Return why a bearing tree cannot use the predictor-corrector, if any.

    The predictor-corrector integrator (ALB 0.4.7) trials every bearing from
    its committed state. Side-effect-free runtimes are probed; thermal and
    active runtimes are checkpointed, evaluated through their normal
    lifecycle, and restored. Every native family therefore qualifies, either
    directly or through checkpoint delegation inside ``multi_pad``. The only
    rejected topology is an external-spool child inside ``multi_pad``: the
    composite passes plain bearing inputs to its children and has no spool
    provider, so such a child cannot be evaluated by any integrator.
    """

    family = config.family
    if family in {"liquid_film", "gas_film", "surrogate", "active_lubricated"}:
        return None
    if family == "multi_pad":
        for child_path, child, _ in _multi_pad_children(config, path):
            if child.control_mode == "external_spool":
                return (
                    f"{child_path} needs an external spool inside multi_pad, "
                    "which has no spool provider"
                )
            issue = _predictor_corrector_support_issue(child, child_path)
            if issue is not None:
                return issue
        return None
    return (
        f"{path} family {family!r} is not supported by the "
        "predictor_corrector integrator"
    )


def _build_runtime(config: BearingConfig) -> object:
    """Build one runtime after the complete config tree has been validated."""

    try:
        if config.family == "active_lubricated":
            return assemble_active_runtime(_active_config(config))
        if config.family == "liquid_film":
            pad = (
                _nondimensional_pad(config)
                if config.unit_system == "nondimensional"
                else _dimensional_pad(config, active=False)
            )
            runtime = _build_liquid_film_runtime(
                pad,
                orifices=_liquid_restrictors(config),
            )
            thermal = _thermal_config(config)
            if thermal is None:
                return runtime
            if config.unit_system == "nondimensional":
                return NodimThermalHydroBearing(runtime, thermal)
            return ThermalHydroBearing(runtime, thermal)
        if config.family == "gas_film":
            film = config.spec["film"]
            assert isinstance(film, Mapping)
            values = _translate(film, _GAS_FILM_MAP)
            values["node_link"] = config.spec.get("node")
            return GasFilmRuntime(GasConfig(**values))
        if config.family == "multi_pad":
            pads = config.spec["pads"]
            assert isinstance(pads, tuple)
            children: list[object] = []
            for item in pads:
                if isinstance(item, str):
                    if config.resource_root is None:
                        raise BuildError(
                            "file-referenced pads require a source document"
                        )
                    child_config = load_bearing_config(
                        config.resource_root / item
                    )
                elif isinstance(item, Mapping):
                    child_spec = _plain(item)
                    child_spec.setdefault("time_step", config.spec["time_step"])
                    child_spec.setdefault("node", config.spec.get("node"))
                    child_spec.setdefault("unit_system", config.unit_system)
                    child_config = BearingConfig(
                        child_spec,
                        resource_root=config.resource_root,
                    )
                else:
                    raise BuildError("invalid multi-pad child")
                children.append(_build_runtime(child_config))
            return MultiPad(*children)  # type: ignore[no-untyped-call]
        if config.family == "surrogate":
            package = config.spec["model_package"]
            runtime = config.spec.get("runtime", {})
            assert isinstance(package, Mapping)
            assert isinstance(runtime, Mapping)
            if config.resource_root is None:
                raise BuildError(
                    "surrogate config requires a document resource root"
                )
            package_path = (
                config.resource_root / str(package["path"])
            ).resolve()
            try:
                package_path.relative_to(config.resource_root)
            except ValueError as exc:
                raise BuildError(
                    "surrogate package path escapes the document directory"
                ) from exc
            # An omitted/null symmetry follows the package declaration; the
            # loader rejects undeclared quadrant-I-only packages instead of
            # silently extrapolating outside the trained quadrant.
            symmetry = package.get("symmetry")
            model = load_albnn_package(
                package_path,
                use_augment=package.get("use_augment"),
                runtime_parameters=_plain(runtime.get("parameters", {})),
                symmetry="package" if symmetry is None else str(symmetry),
                c4_blend_ratio=package.get("c4_blend_ratio"),
            )
            external = runtime.get("spool_mode", "fixed") == "external"
            bearing = SurrogateBearingRuntime(
                model,
                unit_system=config.unit_system,
                node_link=config.spec.get("node"),
                external_spool=external,
                fixed_spool=runtime.get("spool", (0.0, 0.0)),
            )
            base = getattr(model, "base_model", model)
            bearing._batch_artifacts = getattr(base, "batch_artifacts", None)
            return bearing
        raise AssertionError(f"unhandled bearing family: {config.family}")
    except BuildError:
        raise
    except Exception as exc:
        raise BuildError(
            f"failed to build {config.family} bearing: {exc}"
        ) from exc


def build_runtime(config: BearingConfig) -> object:
    """Validate a complete config tree and build one initialized runtime."""

    if not isinstance(config, BearingConfig):
        raise TypeError("config must be BearingConfig")
    _validate_runtime_time_steps(
        config,
        float(config.spec["time_step"]),
        path="config",
    )
    return _build_runtime(config)


__all__ = ["build_runtime"]
