"""Native bearing runtime for an ALBNN 0.4 package."""

from __future__ import annotations

from typing import Any, Protocol

import numpy as np

from ALB.contracts import (
    BearingInput,
    BearingOutput,
    ConvergenceStatus,
    DirectSpoolBearingInput,
    LifecycleState,
    ResultBundle,
    UnitSystem,
    result_snapshot,
)
from ALB.contracts.numeric import FloatArray, finite_real_array
from ALB.core.checkpoint import RuntimeCheckpoint, require_checkpoint_token
from ALB.core.diagnostics import sanitize_exception_message
from ALB.core.lifecycle import RuntimeLifecycle


class _SurrogateModelProtocol(Protocol):
    def input(self, *args: Any, **kwargs: Any) -> None: ...

    def output(self, *args: Any, **kwargs: Any) -> Any: ...


class SurrogateBearingRuntime:
    """Evaluate one packaged ALBNN through the bearing DTO lifecycle."""

    def __init__(
        self,
        model: _SurrogateModelProtocol,
        *,
        unit_system: UnitSystem | str,
        node_link: int | None,
        external_spool: bool,
        fixed_spool: object = (0.0, 0.0),
    ) -> None:
        self._model = model
        # Only the native builder owns freshly loaded, digest-validated artifacts.
        # Caller-owned models can have edited weights or refitted scalers.
        self._batch_artifacts = None
        self.unit_system = UnitSystem.coerce(unit_system)
        self.node_link = node_link
        self.input_dto_type = (
            DirectSpoolBearingInput if external_spool else BearingInput
        )
        self._fixed_spool = finite_real_array(
            fixed_spool,
            "fixed spool",
            shape=(2,),
        )
        if np.any(np.abs(self._fixed_spool) > 1.0):
            raise ValueError("fixed spool values must be within [-1, 1]")
        self._lifecycle = RuntimeLifecycle(
            type(self).__name__,
            input_label="bearing input",
        )
        self._pending: BearingInput | DirectSpoolBearingInput | None = None
        self._latest_output: BearingOutput | None = None
        self._latest_result: ResultBundle | None = None
        self._failure: ResultBundle | None = None
        self._convergence = ConvergenceStatus.pending("input not evaluated")
        self._reset_for_owner()

    @property
    def lifecycle_state(self) -> LifecycleState:
        """Return the current runtime state."""

        return self._lifecycle.state

    @property
    def convergence_status(self) -> ConvergenceStatus:
        """Return cached inference convergence."""

        return self._convergence

    def _reset_for_owner(self) -> None:
        """Reset only lifecycle caches; the packaged model is stateless."""

        self._lifecycle.fail()
        self._pending = None
        self._latest_output = None
        self._latest_result = None
        self._failure = None
        self._convergence = ConvergenceStatus.pending("input not evaluated")
        self._lifecycle.reset()

    def input(self, dto: Any) -> None:
        """Latch one ordinary or direct-spool DTO."""

        self._lifecycle.require_input_slot()
        if not isinstance(dto, self.input_dto_type):
            label = (
                "DirectSpoolBearingInput"
                if self.input_dto_type is DirectSpoolBearingInput
                else "BearingInput"
            )
            raise TypeError(f"surrogate input must be {label}")
        bearing = dto.bearing if isinstance(dto, DirectSpoolBearingInput) else dto
        if bearing.unit_system is not self.unit_system:
            raise ValueError("surrogate input unit_system does not match runtime")
        self._pending = dto
        self._latest_output = None
        self._latest_result = None
        self._convergence = ConvergenceStatus.pending("input not evaluated")
        self._lifecycle.latch()

    def evaluate(self) -> None:
        """Run exactly one restricted package inference."""

        self._evaluate_force(None)

    def commit_force(self, force: FloatArray) -> None:
        """Publish a batched force for the currently latched input exactly once."""
        self._evaluate_force(force)

    def _evaluate_force(self, prepared_force: FloatArray | None) -> None:
        dto = self._pending
        try:
            with self._lifecycle.evaluation():
                assert dto is not None
                bearing = (
                    dto.bearing
                    if isinstance(dto, DirectSpoolBearingInput)
                    else dto
                )
                spool = (
                    dto.spool.spool
                    if isinstance(dto, DirectSpoolBearingInput)
                    else self._fixed_spool
                )
                nodim = self.unit_system is UnitSystem.NONDIMENSIONAL
                if prepared_force is None:
                    self._model.input(bearing.displacement, bearing.velocity, spool, nodim=nodim)
                    prepared_force = self._model.output(nodim=nodim)
                force = finite_real_array(
                    prepared_force,
                    "surrogate force",
                ).reshape(-1)
                if force.shape != (2,):
                    raise ValueError(
                        "packaged surrogate force must contain two values"
                    )
                output = BearingOutput(
                    force,
                    bearing.time,
                    self.unit_system,
                )
                self._latest_output = output
                self._latest_result = result_snapshot(
                    {"force": force, "spool": spool},
                    {
                        "schema": "alb.surrogate-bearing-result.v0.4",
                        "time": bearing.time,
                        "unit_system": self.unit_system.value,
                        "external_spool": isinstance(
                            dto,
                            DirectSpoolBearingInput,
                        ),
                        "converged": True,
                    },
                )
                self._convergence = ConvergenceStatus(
                    0.0,
                    True,
                    message="surrogate inference completed",
                )
                self._pending = None
        except BaseException as exc:
            self._latest_output = None
            self._latest_result = None
            self._failure = result_snapshot(
                {},
                {
                    "schema": "alb.surrogate-bearing-failure.v0.4",
                    "phase": "evaluate",
                    "error_type": type(exc).__name__,
                    "message": sanitize_exception_message(exc),
                    "unit_system": self.unit_system.value,
                    "node_link": self.node_link,
                },
            )
            raise

    def output(self) -> BearingOutput:
        """Return the completed result without inference."""

        self._lifecycle.require_output()
        assert self._latest_output is not None
        return self._latest_output

    def probe_force(self, dto: Any) -> FloatArray:
        """Return the packaged force for ``dto`` without publishing a result.

        The packaged model is stateless, so the force depends only on
        displacement, velocity, and spool opening. Lifecycle and result
        snapshots of the last committed evaluation are unchanged.
        """

        if self._lifecycle.state is not LifecycleState.READY:
            raise RuntimeError(
                "SurrogateBearingRuntime must be ready before probe_force()"
            )
        if not isinstance(dto, self.input_dto_type):
            raise TypeError("surrogate probe input has the wrong DTO type")
        bearing = dto.bearing if isinstance(dto, DirectSpoolBearingInput) else dto
        if bearing.unit_system is not self.unit_system:
            raise ValueError("surrogate input unit_system does not match runtime")
        spool = (
            dto.spool.spool
            if isinstance(dto, DirectSpoolBearingInput)
            else self._fixed_spool
        )
        nodim = self.unit_system is UnitSystem.NONDIMENSIONAL
        self._model.input(
            bearing.displacement,
            bearing.velocity,
            spool,
            nodim=nodim,
        )
        force = finite_real_array(
            self._model.output(nodim=nodim),
            "surrogate force",
        ).reshape(-1)
        if force.shape != (2,):
            raise ValueError("packaged surrogate force must contain two values")
        return force

    def prepare_force(self, dto: Any):
        """Return a pure ForceRequest, or None for a custom scalar-only model."""
        from ALB.dynamics.force_batch import ForceRequest
        from .inference import ALBNN, ALBNNC4Canonical

        model = self._model
        base = model.base_model if isinstance(model, ALBNNC4Canonical) else model
        if type(base) is not ALBNN:
            return None
        if not isinstance(dto, self.input_dto_type):
            raise TypeError("surrogate batch input has the wrong DTO type")
        port = dto.bearing if isinstance(dto, DirectSpoolBearingInput) else dto
        if port.unit_system is not self.unit_system:
            raise ValueError("surrogate input unit_system does not match runtime")
        spool = dto.spool.spool if isinstance(dto, DirectSpoolBearingInput) else self._fixed_spool
        nodim = self.unit_system is UnitSystem.NONDIMENSIONAL
        row = base.input_row(port.displacement, port.velocity, spool, nodim=nodim)
        parameters = next(base.model.parameters())
        artifacts = self._batch_artifacts or (id(base.model), id(base.scaler_X), id(base.scaler_y))
        key = (type(model), artifacts, base.use_augment, base.feature_set,
               tuple(base.input_cols), tuple(base.output_cols), base.target_output,
               parameters.dtype, parameters.device, getattr(model, "blend_ratio", None))
        return ForceRequest(key, self._predict_rows, (row, 1.0 if nodim else model.force_scale))

    @staticmethod
    def probe_force_batch(ports) -> FloatArray:
        """Probe ordered (runtime, DTO) pairs without consuming lifecycle inputs.

        Compatible package rows share a forward pass. Each force is returned
        in its own bearing units. Empty input returns an array of shape (0, 2).
        """
        from ALB.dynamics.force_batch import drive_one, endpoint_forces

        def probe(runtime, dto):
            if runtime.lifecycle_state is not LifecycleState.READY:
                raise RuntimeError("surrogate must be ready before a batch probe")
            request = runtime.prepare_force(dto)
            return runtime.probe_force(dto) if request is None else (yield request)

        forces = drive_one(endpoint_forces([probe(runtime, dto) for runtime, dto in ports]))
        return np.asarray(forces, dtype=float).reshape(-1, 2)

    def _predict_rows(self, rows):
        import pandas as pd
        from .inference import ALBNNC4Canonical

        records, scales = zip(*rows)
        inputs = pd.DataFrame.from_records(records)
        model = self._model
        if isinstance(model, ALBNNC4Canonical):
            force = model.predict_nondim(inputs, combined_forward=True)
        else:
            force = model.predict_nondim(inputs)
        return force * np.asarray(scales)[:, None]

    def checkpoint(self) -> RuntimeCheckpoint:
        """Return an opaque token of the committed lifecycle state (0.4.7).

        The packaged model is stateless (its latest input row is overwritten
        by every inference), so the token covers the lifecycle, the latest
        output/result/convergence, and the pending input only; the torch
        model is referenced, never copied. It lets a multi-pad that also
        contains stateful pads run checkpointed trials.
        """

        return RuntimeCheckpoint(self, [self, self._lifecycle])

    def restore(self, token: object) -> None:
        """Restore the state captured by :meth:`checkpoint`."""

        require_checkpoint_token(token).restore(self)

    def step(self, dto: Any) -> BearingOutput:
        """Compose input, evaluate, and output."""

        self.input(dto)
        self.evaluate()
        return self.output()

    def result_snapshot(self) -> ResultBundle:
        """Return the complete immutable inference result."""

        self._lifecycle.require_output()
        assert self._latest_result is not None
        return self._latest_result

    def failure_snapshot(self) -> ResultBundle:
        """Return the latest sealed inference failure."""

        if self._failure is None:
            raise RuntimeError("no surrogate failure is available")
        return self._failure

    def diagnostic_snapshot(self) -> ResultBundle:
        """Return immutable lifecycle diagnostics."""

        return result_snapshot(
            {},
            {
                "schema": "alb.surrogate-bearing-diagnostic.v0.4",
                "lifecycle_state": self.lifecycle_state.value,
                "unit_system": self.unit_system.value,
                "node_link": self.node_link,
                "converged": self._convergence.converged,
                "has_result": self._latest_result is not None,
                "has_failure": self._failure is not None,
            },
        )


__all__ = ["SurrogateBearingRuntime"]
