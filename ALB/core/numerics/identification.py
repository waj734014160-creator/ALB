"""Pure two-orbit frequency identification shared by analysis and training."""

from __future__ import annotations

from typing import Any

import numpy as np
import scipy.fft as scipy_fft


def _complex_amplitudes(
    time: np.ndarray, frequency: float, signals: np.ndarray
) -> np.ndarray:
    """Retain the legacy FFT scaling, nearest bin, and complex128 conversion."""

    values = []
    for signal in signals:
        samples = np.squeeze(np.asarray(signal))
        spectrum = scipy_fft.rfft(samples) / samples.size * 2
        frequencies = scipy_fft.rfftfreq(samples.size, time[1] - time[0])
        index = int(np.argmin(np.abs(frequencies - frequency)))
        values.append(complex(spectrum[index]))
    return np.asarray(values)


def recognize_kc(
    t: np.ndarray,
    freq: float,
    uxy0: np.ndarray,
    fxy0: np.ndarray,
    uxy1: np.ndarray,
    fxy1: np.ndarray,
    tr: list[float] | None = None,
    **kwargs: Any,
) -> dict[str, np.ndarray]:
    """Identify stiffness and damping from two independent planar orbits.

    Displacement and force arrays have shape ``(2, len(t))``. Forces use the
    restoring-force convention ``f = K @ u + C @ du/dt``; callers negate bearing
    forces when needed. ``tr`` selects fractional start/end sample indices.
    The caller supplies a uniform time grid and a nonsingular displacement
    amplitude matrix. Frequency-bin selection, FFT scaling, inversion, and
    damping conversion preserve the established dynamics implementation.
    Extra keyword arguments remain ignored for compatibility.
    """

    del kwargs
    start_ratio, end_ratio = [0, 1] if tr is None else tr
    start = int(start_ratio * len(t))
    end = int(end_ratio * len(t))
    time = t[start:end]
    displacement0 = uxy0[:, start:end]
    displacement1 = uxy1[:, start:end]
    force0 = np.asarray(fxy0)[:, start:end]
    force1 = np.asarray(fxy1)[:, start:end]
    z0 = _complex_amplitudes(time, freq, displacement0)
    z1 = _complex_amplitudes(time, freq, displacement1)
    displacement = np.asarray([z0, z1]).T
    f0 = _complex_amplitudes(time, freq, force0)
    f1 = _complex_amplitudes(time, freq, force1)
    force = np.asarray([f0, f1]).T
    transfer = force.dot(np.linalg.inv(displacement))
    return {
        "h": transfer,
        "k": transfer.real,
        "c": transfer.imag / 2 / np.pi / freq,
    }
