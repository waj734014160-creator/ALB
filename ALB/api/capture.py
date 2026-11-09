"""Opt-in, detached field and accepted-step telemetry snapshots.

This adapter reads completed native results. It never calls a solver, a
controller, or a valve evaluation method. The default API does not install it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from ALB.contracts import ResultBundle, result_snapshot


FIELD_NAMES = ("pressure", "film_thickness", "temperature", "viscosity")
TELEMETRY_NAMES = ("control_command", "spool", "thermal_t_eff")


@dataclass(frozen=True, slots=True)
class OutputCapturePolicy:
    """Select extra outputs without changing numerical configuration.

    ``field_downsample=None`` retains fields only at the final safe state.
    A positive integer also retains fields at those committed step indices.
    Telemetry has an independent positive sampling interval. Unsupported
    fields are reported as unavailable, never filled with invented values.
    """

    fields: tuple[str, ...] = FIELD_NAMES + TELEMETRY_NAMES
    field_downsample: int | None = None
    telemetry_downsample: int = 1

    def __post_init__(self) -> None:
        fields = tuple(self.fields)
        if not fields or len(set(fields)) != len(fields):
            raise ValueError("fields must be nonempty and unique")
        if any(name not in FIELD_NAMES + TELEMETRY_NAMES for name in fields):
            raise ValueError("unknown output capture field")
        for name in ("field_downsample", "telemetry_downsample"):
            value = getattr(self, name)
            if value is None and name == "field_downsample":
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        object.__setattr__(self, "fields", fields)


def configure_capture(runtime: Any, policy: OutputCapturePolicy | None) -> Any:
    """Enable caching only on runtimes whose ephemeral output needs it."""

    if policy is None:
        return runtime
    if not isinstance(policy, OutputCapturePolicy):
        raise TypeError("output_capture must be OutputCapturePolicy or None")
    runtime._output_capture_fields = policy.fields
    def accepted_state(telemetry: dict[str, Any]) -> ResultBundle:
        """Freeze the accepted ROS2 probe before later Jacobian probes."""
        return capture_runtime(runtime, policy.fields, telemetry_override=telemetry)
    runtime._capture_accepted_state = accepted_state
    for child in (*getattr(runtime, "_pads", ()), *getattr(runtime, "_children", ())):
        configure_capture(child, policy)
    return runtime


def _mesh(model: Any) -> tuple[np.ndarray[Any, Any], np.ndarray[Any, Any]]:
    """Read native node ordering and actual element connectivity."""

    nodes = list(model.nodes.values())
    coordinates = np.asarray([node.coords for node in nodes], dtype=float)
    indices = {node.number: index for index, node in enumerate(nodes)}
    cells = np.asarray(
        [[indices[node.number] for node in element.nodes.values()]
         for element in model.elems.values()], dtype=np.int64,
    )
    return coordinates, cells


def _field(values: Any, coordinates: Any, cells: Any, unit: str,
           coordinate_units: tuple[str, str], **metadata: Any) -> dict[str, Any]:
    """Build one mesh-attached field and reject inconsistent native shapes."""

    data = np.asarray(values, dtype=float).reshape(-1)
    points = np.asarray(coordinates, dtype=float)
    connectivity = np.asarray(cells, dtype=np.int64)
    if points.ndim != 2 or points.shape != (data.size, 2):
        raise ValueError("captured field does not match its native DOF coordinates")
    if connectivity.ndim != 2 or (connectivity.size and (
            connectivity.min() < 0 or connectivity.max() >= data.size)):
        raise ValueError("captured mesh connectivity is invalid")
    return {"values": data, "coordinates": points, "cells": connectivity,
            "unit": unit, "coordinate_units": coordinate_units,
            "location": "node", **metadata}


def _pad_fields(runtime: Any, selected: tuple[str, ...]) -> dict[str, Any]:
    """Read film DOFs, plus the separately cached native thermal mesh."""

    owner = getattr(runtime, "bearing", getattr(runtime, "_solver", runtime))
    model = getattr(owner, "main_model", None)
    if model is None or not hasattr(model, "nodes"):
        return {}
    coordinates, cells = _mesh(model)
    args = model.args
    dimensional = str(getattr(runtime.unit_system, "value", runtime.unit_system)) == "dimensional"
    fields: dict[str, Any] = {}
    if "pressure" in selected:
        pressure = np.asarray(model.latest_result, dtype=float).reshape(-1)
        if pressure.size == coordinates.shape[0]:
            fields["pressure"] = _field(
                pressure * (float(args["ps"]) if dimensional else 1.0),
                coordinates, cells, "Pa" if dimensional else "p/ps", ("rad", "2z/L"),
            )
    if "film_thickness" in selected:
        fields["film_thickness"] = _field(
            np.asarray([node.h for node in model.nodes.values()])
            * (float(args["c"]) if dimensional else 1.0),
            coordinates, cells, "m" if dimensional else "h/c", ("rad", "2z/L"),
        )
    thermal = getattr(runtime, "_captured_thermal", None)
    if thermal is not None:
        if "temperature" in selected:
            fields["temperature"] = _field(
                thermal["temperature"], thermal["coordinates"], thermal["cells"],
                "degC", ("m", "m"),
            )
        if "viscosity" in selected:
            fields["viscosity"] = _field(
                thermal["viscosity"], coordinates, cells, "Pa*s", ("rad", "2z/L"),
            )
    return fields


def capture_runtime(runtime: Any, fields: tuple[str, ...], *,
                    telemetry_override: dict[str, Any] | None = None,
                    fields_unavailable: bool = False) -> ResultBundle:
    """Return a detached tree from a completed native runtime, without solving."""

    pads: dict[str, Any] = {}
    telemetry: dict[str, Any] = {}
    unavailable: dict[str, str] = {}

    def visit(current: Any, key: str) -> None:
        children = (*getattr(current, "_pads", ()), *getattr(current, "_children", ()))
        if children:
            for index, child in enumerate(children):
                visit(child, f"{key}_{index}")
        elif any(name in fields for name in FIELD_NAMES):
            data = {} if fields_unavailable else _pad_fields(current, fields)
            pads[key] = {"fields": data}
            for name in fields:
                if name in FIELD_NAMES and name not in data:
                    unavailable[f"{key}_{name}"] = "not published by this runtime at the accepted state"
        channels: dict[str, Any] = {}
        command = getattr(current, "_captured_command", None)
        spool = getattr(current, "_captured_spool", None)
        if spool is None:
            spool = getattr(current, "_sv", getattr(current, "_fixed_spool", None))
        if key == "pad" and telemetry_override is not None:
            command = telemetry_override.get("control_command", command)
            spool = telemetry_override.get("spool", spool)
        thermal_t_eff = None
        if "thermal_t_eff" in fields:
            published = getattr(current, "_latest_result", None)
            if isinstance(published, ResultBundle):
                thermal_t_eff = published.values.get(
                    "thermal_t_eff", published.values.get("t_eff"),
                )
                if thermal_t_eff is not None and not np.all(np.isfinite(thermal_t_eff)):
                    thermal_t_eff = None
        units: dict[str, str] = {}
        for name, value in (("control_command", command), ("spool", spool),
                            ("thermal_t_eff", thermal_t_eff)):
            if name in fields and value is not None:
                channels[name] = np.asarray(value, dtype=float).reshape(-1).copy()
                units[name] = "degC" if name == "thermal_t_eff" else "normalized"
        if channels:
            common_units = set(units.values())
            telemetry[key] = {**channels, "units": units,
                              "unit": next(iter(common_units)) if len(common_units) == 1 else "mixed"}

    visit(runtime, "pad")
    for name in fields:
        if name in TELEMETRY_NAMES and not any(name in item for item in telemetry.values()):
            unavailable[name] = "not applicable to this runtime"
    return result_snapshot(
        {"pads": pads, "telemetry": telemetry, "unavailable": unavailable},
        {"schema": "alb.output-capture.v1"},
    )


class CaptureObserver:
    """Collect only published physical steps through the existing observer API."""

    def __init__(self, policy: OutputCapturePolicy, bindings: list[Any], final_index: int) -> None:
        self.policy = policy
        self.bindings = bindings
        self.final_index = final_index
        self.coupling: Any = None
        self.records: dict[int, ResultBundle] = {}
        self.last_context: Any = None

    def _capture(self, context: Any, *, final: bool = False) -> None:
        index = context.step_index
        selected = tuple(name for name in self.policy.fields if (
            name in FIELD_NAMES and (final or (
                self.policy.field_downsample is not None
                and index % self.policy.field_downsample == 0))
        ) or (name in TELEMETRY_NAMES and (final or index % self.policy.telemetry_downsample == 0)))
        if not selected:
            return
        mounts = {}
        ros2 = None if self.coupling is None else getattr(self.coupling, "_ros2", None)
        for mount_index, binding in enumerate(self.bindings):
            override = None
            unavailable = False
            accepted = None
            if ros2 is not None and ros2._state is not None:
                model = ros2.models[mount_index]
                accepted = getattr(model, "accepted_capture", None)
                if model.kind == "actuated":
                    override = {"control_command": model.command.copy(),
                                "spool": model.spool(ros2._state[ros2._slices[mount_index]])}
                    unavailable = accepted is None
            if accepted is not None:
                data = dict(accepted.values)
                data["pads"] = {key: {"fields": {name: value for name, value in item["fields"].items()
                                                  if name in selected}}
                                for key, item in data["pads"].items()} if any(name in FIELD_NAMES for name in selected) else {}
                data["telemetry"] = {key: {name: value for name, value in item.items()
                                           if name in selected or name in {"unit", "units"}}
                                     for key, item in data["telemetry"].items()} if any(name in TELEMETRY_NAMES for name in selected) else {}
                bundle = result_snapshot(data, accepted.metadata)
            else:
                bundle = capture_runtime(binding.bearing, selected,
                                         telemetry_override=override,
                                         fields_unavailable=unavailable)
            mounts[f"mount_{mount_index}"] = {"node": binding.node_link, **dict(bundle.values)}
        previous = self.records.get(index)
        if previous is not None:
            for key, data in mounts.items():
                old = previous.values["mounts"][key]
                data["pads"] = {**dict(old["pads"]), **dict(data["pads"])}
                data["telemetry"] = {**dict(old["telemetry"]), **dict(data["telemetry"])}
        self.records[index] = result_snapshot({"mounts": mounts}, {
            "schema": "alb.committed-capture.v1", "step_index": index,
            "time": context.time, "final": final,
        })

    def on_step_completed(self, event: Any) -> None:
        """Observe a committed state; trials never call this method."""
        self.last_context = event.context
        self._capture(event.context, final=event.context.step_index == self.final_index)

    def on_recording_recovered(self, event: Any) -> None:
        """A recording retry must not duplicate samples."""

    def finalize(self) -> None:
        """Retain fields at a safe cancellation or normal completion boundary."""
        if self.last_context is not None:
            self._capture(self.last_context, final=True)

    def snapshots(self) -> tuple[ResultBundle, ...]:
        """Read retained accepted samples in physical step order."""
        return tuple(self.records[key] for key in sorted(self.records))


__all__ = ["OutputCapturePolicy"]
