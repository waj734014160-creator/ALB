"""Reusable IQN-ILS acceleration for coupled fixed-point problems."""
from __future__ import annotations

import math
from numbers import Integral, Real
from typing import Any
import numpy as np
import numpy.typing as npt
from scipy.linalg import solve_triangular

FloatArray = npt.NDArray[np.float64]
IQN_COLUMN_TOLERANCE = 1.0e-10
"""Relative QR diagonal threshold used to reject dependent secant columns."""

def _as_vector(value: Any) -> FloatArray:
    """Return ``value`` as a flat float64 array (no copy for float64 input)."""

    return np.asarray(value, dtype=np.float64).reshape(-1)

def _positive_finite(value: object, name: str) -> float:
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, Real):
        raise TypeError(f"{name} must be a real number")
    result = float(value)
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f"{name} must be finite and > 0")
    return result

def _integer(value: object, name: str, minimum: int) -> int:
    if isinstance(value, (bool, np.bool_)) or not isinstance(
        value, (Integral, np.integer)
    ):
        raise TypeError(f"{name} must be an integer")
    result = int(value)
    if result < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return result

def _filtered_least_squares(
    matrix: FloatArray,
    rhs: FloatArray,
    tolerance: float,
) -> tuple[FloatArray, npt.NDArray[np.intp]] | None:
    """Solve ``min ||V c - rhs||`` dropping nearly dependent columns.

    Columns are ordered newest first. Repeatedly QR-factorize ``V`` and drop
    the first column ``i`` with ``|R_ii| < tolerance``. Returns ``(c, keep)``
    with the kept column indices, or ``None`` when no column survives.
    """

    keep = np.arange(matrix.shape[1])
    while keep.size:
        q, r = np.linalg.qr(matrix[:, keep], mode="reduced")
        diagonal = np.abs(np.diag(r))
        weak = np.flatnonzero(diagonal < tolerance)
        if weak.size == 0:
            coefficients = solve_triangular(r, q.T @ rhs)
            return np.asarray(coefficients, dtype=float), keep
        keep = np.delete(keep, int(weak[0]))
    return None

class IQNILSAccelerator:
    """Interface quasi-Newton acceleration with least-squares inverse Jacobian.

    The first update of a step is ``P^1 = P^0 + omega r^0``. For ``k >= 1``
    the secant columns ``V = [r^k - r^{k-1}, ..., r^1 - r^0]`` and
    ``W = [F~^k - F~^{k-1}, ..., F~^1 - F~^0]`` (newest first, optionally
    followed by the columns of ``reuse_steps`` previous steps) give
    ``c = argmin ||V c + r^k||`` by QR (columns with ``|R_ii| < 1e-10 ||r^k||``
    are dropped, at most ``dim(P)`` newest columns are kept) and
    ``P^{k+1} = F~^k + W c``. For an affine map the iteration terminates in
    at most ``dim(P) + 1`` updates when the full history is retained.

    ``max_columns=None`` preserves the historical update exactly. A positive
    limit retains only that many newest secant columns, including reused steps.
    """

    def __init__(self, omega: float, reuse_steps: int = 0,
                 max_columns: int | None = None) -> None:
        self.omega = _positive_finite(omega, "omega")
        self.reuse_steps = _integer(reuse_steps, "reuse_steps", 0)
        self.max_columns = (
            None if max_columns is None else _integer(max_columns, "max_columns", 1)
        )
        self._residuals: list[FloatArray] = []
        self._trials: list[FloatArray] = []
        self._history: list[tuple[list[FloatArray], list[FloatArray]]] = []
        self.dropped_columns = 0

    def begin_step(self) -> None:
        """Start a new coupled step."""

        self._residuals = []
        self._trials = []

    def _current_columns(self) -> tuple[list[FloatArray], list[FloatArray]]:
        residuals, trials = self._residuals, self._trials
        count = len(residuals)
        v_columns = [
            residuals[index] - residuals[index - 1]
            for index in range(count - 1, 0, -1)
        ]
        w_columns = [
            trials[index] - trials[index - 1]
            for index in range(count - 1, 0, -1)
        ]
        if self.max_columns is not None:
            return v_columns[:self.max_columns], w_columns[:self.max_columns]
        return v_columns, w_columns

    def update(
        self,
        guess: FloatArray,
        trial: FloatArray,
        residual: FloatArray,
    ) -> FloatArray:
        """Return ``P^{k+1}`` from the secant model of this step."""

        current_residual = np.asarray(residual, dtype=float).reshape(-1).copy()
        current_trial = np.asarray(trial, dtype=float).reshape(-1).copy()
        self._residuals.append(current_residual)
        self._trials.append(current_trial)
        if len(self._residuals) == 1:
            return _as_vector(
                np.asarray(guess, dtype=float).reshape(-1)
                + self.omega * current_residual
            )
        v_columns, w_columns = self._current_columns()
        for old_v, old_w in self._history:
            v_columns.extend(old_v)
            w_columns.extend(old_w)
        size = current_residual.size
        if self.max_columns is not None:
            size = min(size, self.max_columns)
        v_columns = v_columns[:size]
        w_columns = w_columns[:size]
        v_matrix = np.column_stack(v_columns)
        w_matrix = np.column_stack(w_columns)
        tolerance = IQN_COLUMN_TOLERANCE * float(np.linalg.norm(current_residual))
        solved = _filtered_least_squares(v_matrix, -current_residual, tolerance)
        if solved is None:
            self.dropped_columns += len(v_columns)
            return _as_vector(
                np.asarray(guess, dtype=float).reshape(-1)
                + self.omega * current_residual
            )
        coefficients, keep = solved
        self.dropped_columns += len(v_columns) - int(keep.size)
        return _as_vector(current_trial + w_matrix[:, keep] @ coefficients)

    def end_step(self) -> None:
        """Store this step's secant columns for optional reuse."""

        if self.reuse_steps > 0:
            v_columns, w_columns = self._current_columns()
            if v_columns:
                self._history.insert(0, (v_columns, w_columns))
                del self._history[self.reuse_steps:]
        self._residuals = []
        self._trials = []
